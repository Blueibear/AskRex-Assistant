"""Innovation C2: reviewed mistakes become data-only regression cases."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rex.lessons import (
    CATEGORIES,
    CURRENT_EVALUATORS,
    MAX_CANDIDATES_PER_OWNER,
    LessonCase,
    LessonsDisabledError,
    LessonsError,
    LessonStoreUnreadableError,
    MistakeLessonStore,
    load_cases,
    run_case,
    summarize,
)

FIXTURE = Path(__file__).parent / "fixtures" / "lessons" / "c2_synthetic_cases.json"


# Deliberate reproductions of the old, defective behaviors each case records.
def _old_whitespace_estimate(case_input: dict[str, Any]) -> dict[str, Any]:
    text = "".join(
        s["text"] if "text" in s else s["repeat"] * s["count"] for s in case_input["segments"]
    )
    return {"tokens": len(text.split())}  # IR-04: runs of spaces counted as nothing


def _old_sanitizing_identity(case_input: dict[str, Any]) -> dict[str, Any]:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "", case_input["user_id"]).strip(".")
    return {"accepted": bool(cleaned)}  # invalid IDs were rewritten into valid ones


def _old_promoting_transition(case_input: dict[str, Any]) -> dict[str, Any]:
    return {"allowed": True}  # any later evidence could promote an action to verified


def _old_success_status(case_input: dict[str, Any]) -> dict[str, Any]:
    ok = case_input["status"].lower() in {"success", "ok", "verified"}
    return {"state": "verified" if ok else "failed"}  # a 2xx-style flag counted as proof


def _old_news_fallthrough(case_input: dict[str, Any]) -> dict[str, Any]:
    return {"intent_type": "none"}  # live news went straight to ungrounded generation


OLD_BEHAVIOR = {
    "context_budget": _old_whitespace_estimate,
    "user_id_validation": _old_sanitizing_identity,
    "action_transition": _old_promoting_transition,
    "legacy_status": _old_success_status,
    "intent_route": _old_news_fallthrough,
}

SYNTHETIC = {
    "category": "user_id_validation",
    "capability": "identity.validate_user_id",
    "case_input": {"user_id": "../cole"},
    "observed": {"accepted": True},
    "expected": {"accepted": False},
    "app_version": "test",
    "evidence_class": "synthetic",
}


def _store(tmp_path: Path, *, enabled: bool = True) -> MistakeLessonStore:
    return MistakeLessonStore(enabled=enabled, root_for=lambda owner: tmp_path / owner / "lessons")


def _store_file(tmp_path: Path, owner: str) -> Path:
    return tmp_path / owner / "lessons" / "candidates.json"


def test_fixture_holds_five_distinct_synthetic_cases() -> None:
    cases = load_cases(FIXTURE)
    assert len(cases) == 5
    assert {case.category for case in cases} == set(CATEGORIES)
    assert all(case.evidence_class == "synthetic" for case in cases)


@pytest.mark.parametrize("case", load_cases(FIXTURE), ids=lambda case: case.case_id)
def test_each_case_passes_on_current_behavior(case: LessonCase) -> None:
    result = run_case(case)
    assert result.passed, result.observed


@pytest.mark.parametrize("case", load_cases(FIXTURE), ids=lambda case: case.case_id)
def test_each_case_fails_against_the_recreated_old_behavior(case: LessonCase) -> None:
    result = run_case(case, {**CURRENT_EVALUATORS, **OLD_BEHAVIOR})
    assert not result.passed, result.observed


def test_collection_flag_is_strictly_opt_in() -> None:
    from rex.config import AppConfig, load_config

    assert AppConfig().mistake_lessons_enabled is False
    base = {"models": {"llm_provider": "transformers", "llm_model": "sshleifer/tiny-gpt2"}}
    assert load_config(json_config=base, reload=True).mistake_lessons_enabled is False
    for value, expected in ((True, True), ("true", False), (1, False), (None, False)):
        cfg = load_config(
            json_config={**base, "innovations": {"mistake_lessons": value}}, reload=True
        )
        assert cfg.mistake_lessons_enabled is expected
    assert MistakeLessonStore.from_settings(SimpleNamespace()).collection_enabled is False
    flag = SimpleNamespace(mistake_lessons_enabled="true")
    assert MistakeLessonStore.from_settings(flag).collection_enabled is False


def test_disabled_collection_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(LessonsDisabledError):
        _store(tmp_path, enabled=False).record_candidate("james", **SYNTHETIC)
    assert not _store_file(tmp_path, "james").exists()


def test_reviewed_candidate_becomes_a_passing_regression(tmp_path: Path) -> None:
    store = _store(tmp_path)
    candidate = store.record_candidate("james", **SYNTHETIC)
    assert candidate.status == "candidate"
    assert store.approved_cases("james") == []

    with pytest.raises(LessonsError, match="redacted"):
        store.review("james", candidate.candidate_id, approve=True)
    approved = store.review("james", candidate.candidate_id, approve=True, redaction_confirmed=True)
    assert approved.status == "approved" and approved.redaction_confirmed
    with pytest.raises(LessonsError, match="already reviewed"):
        store.review("james", candidate.candidate_id, approve=False)

    (case,) = store.approved_cases("james")
    assert run_case(case).passed
    assert not run_case(case, {**CURRENT_EVALUATORS, **OLD_BEHAVIOR}).passed
    assert LessonCase.from_dict(json.loads(json.dumps(case.to_dict()))) == case


def test_rejected_candidates_are_not_regressions(tmp_path: Path) -> None:
    store = _store(tmp_path)
    candidate = store.record_candidate("james", **SYNTHETIC)
    rejected = store.review("james", candidate.candidate_id, approve=False)
    assert rejected.status == "rejected" and not rejected.redaction_confirmed
    assert store.approved_cases("james") == []


def test_candidates_are_private_to_their_owner(tmp_path: Path) -> None:
    store = _store(tmp_path)
    candidate = store.record_candidate("james", **SYNTHETIC)
    assert store.list_candidates("cole") == []
    with pytest.raises(LessonsError, match="no such candidate"):
        store.review("cole", candidate.candidate_id, approve=True, redaction_confirmed=True)
    assert store.list_candidates("james")[0].status == "candidate"
    assert not _store_file(tmp_path, "cole").exists()
    for owner in ("../james", "", "con", "james/../cole"):
        with pytest.raises(ValueError):
            store.list_candidates(owner)


def test_only_synthetic_cases_are_repository_safe(tmp_path: Path) -> None:
    store = _store(tmp_path)
    private = store.record_candidate("james", **{**SYNTHETIC, "evidence_class": "owner_reported"})
    synthetic = store.record_candidate("james", **SYNTHETIC)
    for candidate in (private, synthetic):
        store.review("james", candidate.candidate_id, approve=True, redaction_confirmed=True)
    assert len(store.approved_cases("james")) == 2
    (safe,) = store.approved_cases("james", repository_safe_only=True)
    assert safe.evidence_class == "synthetic"


def test_disabling_collection_keeps_review_and_approved_regressions(tmp_path: Path) -> None:
    pending = _store(tmp_path).record_candidate("james", **SYNTHETIC)
    disabled = _store(tmp_path, enabled=False)
    disabled.review("james", pending.candidate_id, approve=True, redaction_confirmed=True)
    assert len(disabled.approved_cases("james")) == 1
    with pytest.raises(LessonsDisabledError):
        disabled.record_candidate("james", **SYNTHETIC)


@pytest.mark.parametrize(
    "change",
    [
        {"category": "python_code"},
        {"evidence_class": "verified"},
        {"observed": {"accepted": False}},  # not a mistake
        {"case_input": {"user_id": "x", "extra": 1}},
        {"case_input": {"user_id": print}},
        {"case_input": {"user_id": "bad\x00id"}},
        {"expected": {"accepted": "no"}},
        {"capability": "x" * 200},
        {
            "category": "context_budget",
            "case_input": {"segments": [{"repeat": " ", "count": 10**9}]},
            "observed": {"min_tokens": 1},
            "expected": {"min_tokens": 2},
        },
        {
            "category": "action_transition",
            "case_input": {"path": ["attempted"], "target": "rolled_back"},
            "observed": {"allowed": True},
            "expected": {"allowed": False},
        },
    ],
)
def test_malformed_candidates_are_refused_without_writing(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    with pytest.raises(LessonsError):
        _store(tmp_path).record_candidate("james", **{**SYNTHETIC, **change})
    assert not _store_file(tmp_path, "james").exists()


def test_unreadable_store_is_never_overwritten(tmp_path: Path) -> None:
    path = _store_file(tmp_path, "james")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{not json")
    store = _store(tmp_path)
    with pytest.raises(LessonStoreUnreadableError):
        store.record_candidate("james", **SYNTHETIC)
    with pytest.raises(LessonStoreUnreadableError):
        store.list_candidates("james")
    assert path.read_bytes() == b"{not json"


def test_owner_candidate_limit_is_bounded(tmp_path: Path) -> None:
    store = _store(tmp_path)
    path = _store_file(tmp_path, "james")
    store.record_candidate("james", **SYNTHETIC)
    payload = json.loads(path.read_text(encoding="utf-8"))
    record = payload["candidates"][0]
    payload["candidates"] = [
        {**record, "candidate_id": f"{index:032x}"} for index in range(MAX_CANDIDATES_PER_OWNER)
    ]
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(LessonsError, match="limit"):
        store.record_candidate("james", **SYNTHETIC)
    assert path.read_bytes() == before


def test_case_files_refuse_unknown_schema_and_duplicates(tmp_path: Path) -> None:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{**raw[0], "schema": "other"}]), encoding="utf-8")
    with pytest.raises(LessonsError):
        load_cases(bad)
    bad.write_text(json.dumps([raw[0], raw[0]]), encoding="utf-8")
    with pytest.raises(LessonsError, match="unique"):
        load_cases(bad)


def _cli(monkeypatch: pytest.MonkeyPatch, store: MistakeLessonStore, *argv: str) -> int:
    from rex import cli
    from rex.commands import lessons as lessons_cmd

    monkeypatch.setattr(lessons_cmd, "_store", lambda: store)
    args = cli.create_parser().parse_args(["lessons", *argv])
    return args.func(args)


def test_cli_owner_review_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    candidate_file = tmp_path / "candidate.json"
    candidate_file.write_text(
        json.dumps(
            {
                "category": "intent_route",
                "capability": "intent.current_info",
                "input": {"text": "private headline question about latest news today"},
                "observed": {"intent_types": ["none"]},
                "expected": {"intent_types": ["current_info", "current_info_unavailable"]},
                "evidence_class": "owner_reported",
            }
        ),
        encoding="utf-8",
    )
    disabled = _store(tmp_path / "store", enabled=False)
    assert _cli(monkeypatch, disabled, "add", str(candidate_file), "--user", "james") == 1
    assert "off" in capsys.readouterr().out

    store = _store(tmp_path / "store")
    assert _cli(monkeypatch, store, "add", str(candidate_file), "--user", "james") == 0
    (candidate,) = store.list_candidates("james")
    capsys.readouterr()
    assert _cli(monkeypatch, store, "list", "--user", "james") == 0
    listed = capsys.readouterr().out
    assert candidate.candidate_id in listed and "private headline" not in listed

    cid = candidate.candidate_id
    assert _cli(monkeypatch, store, "review", cid, "--approve", "--user", "james") == 1
    assert _cli(monkeypatch, store, "review", cid, "--approve", "--user", "cole") == 1
    assert store.list_candidates("james")[0].status == "candidate"
    approve = ("review", cid, "--approve", "--confirm-redacted", "--user", "james")
    assert _cli(monkeypatch, store, *approve) == 0

    capsys.readouterr()
    assert _cli(monkeypatch, store, "run", "--user", "james") == 0
    assert "1 of 1 lesson cases passed" in capsys.readouterr().out
    assert _cli(monkeypatch, store, "run", "--user", "james", "--fixtures", str(FIXTURE)) == 0
    assert "6 of 6 lesson cases passed" in capsys.readouterr().out
    assert _cli(monkeypatch, store, "run", "--user", "cole") == 0
    assert "0 of 0" in capsys.readouterr().out


def test_cli_refuses_invalid_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli(monkeypatch, _store(tmp_path), "list", "--user", "../james") == 1
    assert not list(tmp_path.iterdir())


def test_run_summary_is_content_free() -> None:
    results = [run_case(case) for case in load_cases(FIXTURE)]
    summary = summarize(results)
    assert summary == {"total": 5, "passed": 5, "failed": []}
    assert "news" not in json.dumps(summary) and "james" not in json.dumps(summary)
