"""Two-user regression coverage for Electron-owned private and shared data."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch


def test_tasks_bridge_saves_an_inert_workflow_for_its_bound_owner(tmp_path, monkeypatch, capsys):
    from bridge.rex_tasks_bridge import main
    from rex.workflow import Workflow

    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))
    request = {
        "command": "save_workflow_draft",
        "user": "alice",
        "title": "Check backup",
        "planned_step": "Review the latest archive",
    }
    monkeypatch.setattr(
        "sys.stdin", StringIO(json.dumps(request | {"data_scope": "shared_household"}))
    )
    main()
    assert not json.loads(capsys.readouterr().out)["ok"]
    assert list(tmp_path.iterdir()) == []

    request = request | {"data_scope": "private", "owner_user_id": "bob"}
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(request)))
    main()
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    (draft,) = Workflow.list_owned_drafts(actor_user_id="alice")
    assert draft.title == "Check backup"
    assert draft.status == "draft"
    assert draft.steps[0].description == "Review the latest archive"
    assert draft.steps[0].tool_call is None
    assert not Workflow.list_owned_drafts(actor_user_id="bob")

    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(request | {"planned_step": "x" * 2001})))
    main()
    assert not json.loads(capsys.readouterr().out)["ok"]
    assert len(Workflow.list_owned_drafts(actor_user_id="alice")) == 1

    with patch.object(Workflow, "load_owned_draft", side_effect=OSError("private failure detail")):
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(request)))
        main()
    assert json.loads(capsys.readouterr().out) == {
        "ok": False,
        "error": "Could not confirm that the draft was saved.",
    }


def test_tasks_bridge_previews_the_saved_light_step_before_requesting_review(
    tmp_path, monkeypatch, capsys
):
    from bridge.rex_tasks_bridge import main
    from rex.workflow import Workflow
    from rex.workflow_runner import list_pending_approvals

    monkeypatch.setenv("ASKREX_USERS_DATA_DIR", str(tmp_path))

    def send(command, **data):
        payload = {"command": command, "user": "alice", "data_scope": "private"} | data
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))
        main()
        return json.loads(capsys.readouterr().out)

    inputs = {"title": " Evening lights ", "entity_id": "light.entry", "power": "off"}
    for entity_id in ("Entry light", "switch.entry", "light.entry\n", "../light.entry"):
        assert not send("save_light_power_draft", **(inputs | {"entity_id": entity_id}))["ok"]
    assert not send("save_light_power_draft", **(inputs | {"power": "toggle"}))["ok"]
    assert not send("save_light_power_draft", **(inputs | {"data_scope": "shared_household"}))["ok"]
    assert not list(tmp_path.rglob("*.json"))

    with patch("rex.scheduler.get_scheduler", side_effect=AssertionError("scheduler used")):
        result = send("save_light_power_draft", **inputs)
        assert result["ok"] is True
        preview = result["preview"]
        draft = Workflow.load_owned_draft(preview["workflowId"], actor_user_id="alice")
        step = draft.steps[0]
        assert draft.status == "draft"
        assert preview["title"] == "Evening lights"
        assert preview["description"] == "Turn off light.entry"
        assert step.tool_call.tool == "home_assistant_call_service"
        assert step.tool_call.args == {
            "domain": "light",
            "service": "turn_off",
            "entity_id": "light.entry",
        }
        assert step.requires_approval is True
        assert not list(tmp_path.rglob("apr_*.json"))

        review = {
            "workflow_id": preview["workflowId"],
            "step_id": preview["stepId"],
            "digest": preview["digest"],
        }
        assert not send("request_workflow_review", **review, user="bob")["ok"]
        assert not send("request_workflow_review", **review, data_scope="shared_household")["ok"]
        assert not list(tmp_path.rglob("apr_*.json"))

        path = Workflow.record_path(draft.workflow_id, tmp_path / "alice" / "workflows")
        step.tool_call.args["entity_id"] = "light.other"
        path.write_text(draft.model_dump_json(), encoding="utf-8")
        assert not send("request_workflow_review", **review)["ok"]
        assert not list(tmp_path.rglob("apr_*.json"))

        step.tool_call.args["entity_id"] = "light.entry"
        path.write_text(draft.model_dump_json(), encoding="utf-8")
        for _ in range(2):
            assert send("request_workflow_review", **review) == {"ok": True}

    (record,) = list(tmp_path.rglob("apr_*.json"))
    assert list_pending_approvals(record.parent) == []
    pending = Workflow.load_owned_step_review(record.stem, actor_user_id="alice")
    assert pending.status == "pending"
    assert pending.step_digest == preview["digest"]
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice").status == "draft"

    assert send("list_workflow_reviews") == {
        "ok": True,
        "reviews": [
            {
                "approvalId": record.stem,
                "digest": preview["digest"],
                "title": "Evening lights",
                "description": "Turn off light.entry",
            }
        ],
        "next": None,
    }
    assert send("list_workflow_reviews", user="bob")["reviews"] == []
    assert send("list_workflow_reviews", after=record.stem)["reviews"] == []
    assert not send("list_workflow_reviews", after="../private")["ok"]

    exact = {"approval_id": record.stem, "digest": preview["digest"]}
    assert send("get_workflow_review", **exact) == {
        "ok": True,
        "description": "Turn off light.entry",
    }
    assert not send("get_workflow_review", **exact, user="bob")["ok"]
    assert not send("decide_workflow_review", **exact, decision="approved", user="bob")["ok"]
    assert not send(
        "decide_workflow_review", **exact, decision="approved", data_scope="shared_household"
    )["ok"]
    assert not send(
        "decide_workflow_review", **(exact | {"digest": "0" * 64}), decision="approved"
    )["ok"]

    step.tool_call.args["entity_id"] = "light.other"
    path.write_text(draft.model_dump_json(), encoding="utf-8")
    assert not send("decide_workflow_review", **exact, decision="approved")["ok"]
    altered = review | {"digest": step.approval_digest()}
    assert send("request_workflow_review", **altered) == {"ok": True}
    other = next(path for path in tmp_path.rglob("apr_*.json") if path != record)
    assert not send("get_workflow_review", approval_id=other.stem, digest=altered["digest"])["ok"]
    assert not send(
        "decide_workflow_review",
        approval_id=other.stem,
        digest=altered["digest"],
        decision="approved",
    )["ok"]

    step.tool_call.args["entity_id"] = "light.entry"
    path.write_text(draft.model_dump_json(), encoding="utf-8")
    with patch("rex.scheduler.get_scheduler", side_effect=AssertionError("scheduler used")):
        assert send("decide_workflow_review", **exact, decision="denied") == {
            "ok": True,
            "decision": "denied",
        }
        assert not send("decide_workflow_review", **exact, decision="approved")["ok"]
        assert not send("get_workflow_review", **exact)["ok"]
        assert send("list_workflow_reviews")["reviews"] == []
    assert Workflow.load_owned_draft(draft.workflow_id, actor_user_id="alice").status == "draft"


def test_task_bridge_isolates_two_users(tmp_path: Path, monkeypatch) -> None:
    from bridge import rex_tasks_bridge
    from rex.scheduler import Scheduler

    scheduler = Scheduler(storage_path=tmp_path / "jobs.json")
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)

    james_task = rex_tasks_bridge._handle_save(
        "james",
        {"name": "James private task", "prompt": "private", "schedule": "Every hour"},
    )["task"]
    cole_task = rex_tasks_bridge._handle_save(
        "cole",
        {"name": "Cole private task", "prompt": "private", "schedule": "Every hour"},
    )["task"]

    assert [task["id"] for task in rex_tasks_bridge._handle_list("james")["tasks"]] == [
        james_task["id"]
    ]
    assert [task["id"] for task in rex_tasks_bridge._handle_list("cole")["tasks"]] == [
        cole_task["id"]
    ]
    assert rex_tasks_bridge._handle_delete("james", cole_task["id"])["ok"] is False
    assert scheduler.get_job(cole_task["id"]) is not None


def test_legacy_unowned_tasks_are_quarantined(tmp_path: Path, monkeypatch) -> None:
    from bridge import rex_tasks_bridge
    from rex.scheduler import Scheduler

    scheduler = Scheduler(storage_path=tmp_path / "jobs.json")
    scheduler.add_job(job_id="legacy", name="Unowned", schedule="interval:3600")
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)

    james = rex_tasks_bridge._handle_list("james")
    cole = rex_tasks_bridge._handle_list("cole")
    assert james["tasks"] == cole["tasks"] == []
    assert james["legacy_unowned_count"] == cole["legacy_unowned_count"] == 1


def test_task_bridge_reports_interrupted_occurrence_to_owner(tmp_path: Path, monkeypatch) -> None:
    from bridge import rex_tasks_bridge
    from rex.scheduler import Scheduler

    now = datetime(2026, 11, 24, 23, tzinfo=UTC)
    path = tmp_path / "jobs.json"
    scheduler = Scheduler(path, now_func=lambda: now)
    scheduler.add_job(job_id="interrupted", metadata={"owner_user_id": "james"})
    rows = json.loads(path.read_text(encoding="utf-8"))
    rows[0]["dispatch_claimed"] = True
    path.write_text(json.dumps(rows), encoding="utf-8")

    assert not scheduler.run_job("interrupted", force=True)
    monkeypatch.setattr("rex.scheduler.get_scheduler", lambda: scheduler)
    (task,) = rex_tasks_bridge._handle_list("james")["tasks"]
    assert task["lastInterruptedAt"] == now.isoformat()
    assert "lastRun" not in task
    assert rex_tasks_bridge._handle_list("cole")["tasks"] == []


def test_shopping_payload_requires_explicit_shared_scope() -> None:
    """The main process cannot silently relabel private data as household data."""
    source = Path("bridge/rex_shopping_list_bridge.py").read_text(encoding="utf-8")
    assert 'payload.get("data_scope") != "shared_household"' in source
    assert "added_by=actor_user_id" in source
