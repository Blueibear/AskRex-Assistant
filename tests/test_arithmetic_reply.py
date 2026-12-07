"""Deterministic arithmetic replies pass the evidence gate only when correct."""

from __future__ import annotations

import pytest

from rex.actions.dispatcher import ActionResult
from rex.context.builder import ContextPackage
from rex.evidence import UNSUPPORTED_FACTUAL_RESPONSE
from rex.response.arithmetic import is_verified_arithmetic_reply
from rex.response.builder import ResponseBuilder


@pytest.mark.parametrize(
    ("reply", "transcript"),
    [
        ("17 multiplied by 19 is 323.", ""),
        ("17 times 19 equals 323", ""),
        ("17 x 19 = 323.", ""),
        ("2 plus 3 times 4 is 14.", ""),
        ("10 divided by 4 is 2.5.", ""),
        ("5 minus 8 is -3.", ""),
        ("1 plus 1 is 2. So 2 times 2 is 4.", ""),
        ("323.", "What is 17 times 19?"),
        ("It's 323.", "what's 17 multiplied by 19"),
        ("The answer is 14", "calculate 2 plus 3 times 4"),
        ("17 × 19 = 323", ""),
    ],
)
def test_correct_arithmetic_is_verified(reply: str, transcript: str) -> None:
    assert is_verified_arithmetic_reply(reply, transcript) is True


@pytest.mark.parametrize(
    ("reply", "transcript"),
    [
        ("17 multiplied by 19 is 333.", ""),
        ("2 plus 3 times 4 is 20.", ""),
        ("10 divided by 3 is 3.33.", ""),
        ("10 divided by 0 is 0.", ""),
        ("17 times 19 is 323. Paris is the capital of France.", ""),
        ("17 times 19 is 323, which is a prime number.", ""),
        ("323.", "what is the population of Dallas"),
        ("323.", ""),
        ("333.", "what is 17 times 19"),
        ("About 323.", "what is 17 times 19"),
        ("1 plus 1 is 2. 2 plus 2 is 4. 3 plus 3 is 6. 4 plus 4 is 8.", ""),
        (" + ".join(["1"] * 9) + " is 9.", ""),
        ("", "what is 1 plus 1"),
        ("17 times 19 is 323." + " " * 300, ""),
        ("-5 plus 3 is -2.", ""),
    ],
)
def test_wrong_rounded_mixed_or_unbounded_replies_are_not_verified(
    reply: str, transcript: str
) -> None:
    assert is_verified_arithmetic_reply(reply, transcript) is False


def _build(text: str, transcript: str = "", **extra) -> str:
    action = ActionResult(success=True, response=text, model_generated=True, **extra)
    return ResponseBuilder().build(action, ContextPackage(), transcript=transcript).text


def test_builder_delivers_a_verified_calculation() -> None:
    assert _build("17 multiplied by 19 is 323.") == "17 multiplied by 19 is 323."
    assert _build("323.", transcript="what is 17 times 19") == "323."


def test_builder_still_refuses_wrong_or_mixed_model_arithmetic() -> None:
    assert _build("17 multiplied by 19 is 333.") == UNSUPPORTED_FACTUAL_RESPONSE
    assert _build("17 times 19 is 323. The store opens at 9.") == UNSUPPORTED_FACTUAL_RESPONSE


def test_required_live_evidence_is_never_satisfied_by_arithmetic() -> None:
    assert _build("2 plus 2 is 4.", requires_evidence=True) == UNSUPPORTED_FACTUAL_RESPONSE
