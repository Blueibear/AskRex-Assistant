"""PERF-02 resident typed plan channel request and preview contract.

Evidence class: local_automated. The preview is produced by the real
``plan_review_preview`` and validated by the desktop-side parser.
"""

from __future__ import annotations

import json

import pytest

from rex.actions.plan_approvals import (
    MAX_PLAN_REVIEW_PREVIEW_CHARS,
    PlanActionReview,
    PlanApprovalBinding,
    action_digest,
    plan_review_preview,
)
from rex.background.desktop_agent import (
    DESKTOP_TYPED_PLAN_TYPE,
    MAX_DESKTOP_PLAN_PREVIEW_CHARS,
    parse_desktop_request,
    parse_plan_step_preview,
)


def _request(objective: str, agent: str = "", workspace: str = "") -> list[str]:
    return ["owner_a", "epoch-1", agent, workspace, objective]


def test_plan_request_carries_only_owner_visit_and_objective() -> None:
    parsed = parse_desktop_request(
        _request("Check CPU then memory"), channel=DESKTOP_TYPED_PLAN_TYPE
    )
    assert parsed == ("owner_a", "epoch-1", "", "", "Check CPU then memory")


@pytest.mark.parametrize(
    "request_fields",
    [
        _request(""),
        _request("   "),
        _request("x" * 513),
        _request("bad\x00byte"),
        _request("escape\x1b[2J"),
        _request("ok", agent="agent_a"),
        _request("ok", workspace="private"),
        ["../owner", "epoch-1", "", "", "ok"],
        ["owner_a", "", "", "", "ok"],
        ["owner_a", "epoch-1", "", "", "ok", "extra"],
    ],
)
def test_malformed_plan_requests_are_refused(request_fields: list[str]) -> None:
    with pytest.raises(ValueError):
        parse_desktop_request(request_fields, channel=DESKTOP_TYPED_PLAN_TYPE)


def test_core_preview_and_desktop_parser_agree() -> None:
    assert MAX_DESKTOP_PLAN_PREVIEW_CHARS == MAX_PLAN_REVIEW_PREVIEW_CHARS
    args = {"level": 30}
    binding = PlanApprovalBinding(
        "owner_a",
        "plan-1",
        "plan-1:set_volume",
        "set_volume",
        action_digest("set_volume", args),
        "sha256:" + "5" * 64,
    )
    preview = plan_review_preview(PlanActionReview(binding, "set_volume", "mutation", args))

    assert parse_plan_step_preview(preview) == {
        "arguments": {"level": 30},
        "operation": "mutation",
        "step": "set_volume",
        "tool": "set_volume",
    }


@pytest.mark.parametrize(
    "preview",
    [
        None,
        "",
        "[]",
        "not json",
        json.dumps({"arguments": {}, "operation": "mutation", "step": "s", "tool": "t", "x": 1}),
        json.dumps({"arguments": [], "operation": "mutation", "step": "s", "tool": "t"}),
        json.dumps({"arguments": {}, "operation": "delete", "step": "s", "tool": "t"}),
        json.dumps({"arguments": {}, "operation": "read", "step": "Bad Step", "tool": "t"}),
        json.dumps({"arguments": {}, "operation": "read", "step": "s", "tool": ""}),
        json.dumps({"arguments": {"v": "x" * 3000}, "operation": "read", "step": "s", "tool": "t"}),
    ],
)
def test_desktop_refuses_previews_it_cannot_show_exactly(preview) -> None:
    with pytest.raises(ValueError):
        parse_plan_step_preview(preview)
