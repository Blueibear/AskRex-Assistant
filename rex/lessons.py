"""Innovation C2: mistakes become executable, data-only regression lessons.

A *mistake candidate* records one owner-reported or synthetic failure: the
input, the wrong outcome that was observed and the corrected expected outcome.
Candidates are private to their validated owner, stored apart from ordinary
memory facts and procedural memory, and carry no executable content. Only the
categories below are supported; each one is evaluated against an existing
deterministic Rex boundary, never against model output.

Collection is off unless ``innovations.mistake_lessons`` is explicitly true.
Turning it off stops new candidates while review and approved regressions keep
working (the documented rollback). An approved case is a regression the owner
reviewed and confirmed as redacted. Only ``synthetic`` cases are eligible for a
committed repository fixture; owner-reported cases stay in private storage.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rex.file_transactions import atomic_write_text, file_transaction, is_redirected_path
from rex.identity import validate_user_id
from rex.runtime_paths import user_data_dir

STORE_SCHEMA = "askrex.mistake_lessons.v1"
CASE_SCHEMA = "askrex.lesson_case.v1"
MAX_CANDIDATES_PER_OWNER = 200
MAX_TEXT_CHARS = 2_000
MAX_REPEAT_COUNT = 100_000
MAX_SEGMENTS = 16

STATUS_CANDIDATE = "candidate"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
EVIDENCE_CLASSES = frozenset({"synthetic", "owner_reported"})

_ACTION_STATES = (
    "planned",
    "authorized",
    "attempted",
    "completed",
    "verified",
    "unverified",
    "failed",
    "cancelled",
)


class LessonsError(ValueError):
    """A candidate, review or case was refused; nothing was stored."""


class LessonsDisabledError(LessonsError):
    """Candidate collection is off (``innovations.mistake_lessons`` is not true)."""


class LessonStoreUnreadableError(LessonsError):
    """The owner's store exists but cannot be trusted; it is left untouched."""


# ---------------------------------------------------------------------------
# Data-only schema validation
# ---------------------------------------------------------------------------


def _text(value: object, field: str, *, limit: int = MAX_TEXT_CHARS) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise LessonsError(f"{field} must be a non-empty string of at most {limit} characters")
    if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in value):
        raise LessonsError(f"{field} contains control characters")
    return value


def _exact_keys(value: object, field: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise LessonsError(f"{field} must contain exactly {sorted(keys)}")
    return value


def _bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise LessonsError(f"{field} must be true or false")
    return value


def _state(value: object, field: str) -> str:
    if value not in _ACTION_STATES:
        raise LessonsError(f"{field} must be a canonical action state")
    return str(value)


def _segments(value: object) -> list[dict[str, Any]]:
    """Text is described as data so a long whitespace run stays compact."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_SEGMENTS:
        raise LessonsError(f"input.segments must hold 1 to {MAX_SEGMENTS} segments")
    clean: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict) and set(item) == {"text"}:
            clean.append({"text": _text(item["text"], "segment text")})
        elif isinstance(item, dict) and set(item) == {"repeat", "count"}:
            unit = _text(item["repeat"], "segment repeat", limit=8)
            count = item["count"]
            if isinstance(count, bool) or not isinstance(count, int):
                raise LessonsError("segment count must be an integer")
            if not 1 <= count <= MAX_REPEAT_COUNT:
                raise LessonsError(f"segment count must be 1 to {MAX_REPEAT_COUNT}")
            clean.append({"repeat": unit, "count": count})
        else:
            raise LessonsError("each segment is either {text} or {repeat, count}")
    return clean


def _render_segments(segments: Sequence[Mapping[str, Any]]) -> str:
    return "".join(
        seg["text"] if "text" in seg else seg["repeat"] * int(seg["count"]) for seg in segments
    )


def _input_context_budget(value: object) -> dict[str, Any]:
    raw = _exact_keys(value, "input", {"segments"})
    return {"segments": _segments(raw["segments"])}


def _outcome_context_budget(value: object, field: str) -> dict[str, Any]:
    raw = _exact_keys(value, field, {"min_tokens"})
    tokens = raw["min_tokens"]
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        raise LessonsError(f"{field}.min_tokens must be a non-negative integer")
    return {"min_tokens": tokens}


def _input_user_id(value: object) -> dict[str, Any]:
    raw = _exact_keys(value, "input", {"user_id"})
    return {"user_id": _text(raw["user_id"], "input.user_id", limit=128)}


def _outcome_accepted(value: object, field: str) -> dict[str, Any]:
    raw = _exact_keys(value, field, {"accepted"})
    return {"accepted": _bool(raw["accepted"], f"{field}.accepted")}


def _input_transition(value: object) -> dict[str, Any]:
    raw = _exact_keys(value, "input", {"path", "target"})
    path = raw["path"]
    if not isinstance(path, list) or len(path) > len(_ACTION_STATES):
        raise LessonsError("input.path must be a short list of action states")
    return {
        "path": [_state(item, "input.path") for item in path],
        "target": _state(raw["target"], "input.target"),
    }


def _outcome_allowed(value: object, field: str) -> dict[str, Any]:
    raw = _exact_keys(value, field, {"allowed"})
    return {"allowed": _bool(raw["allowed"], f"{field}.allowed")}


def _input_status(value: object) -> dict[str, Any]:
    raw = _exact_keys(value, "input", {"status"})
    return {"status": _text(raw["status"], "input.status", limit=64)}


def _outcome_state(value: object, field: str) -> dict[str, Any]:
    raw = _exact_keys(value, field, {"state"})
    return {"state": _state(raw["state"], f"{field}.state")}


def _input_text(value: object) -> dict[str, Any]:
    raw = _exact_keys(value, "input", {"text"})
    return {"text": _text(raw["text"], "input.text")}


def _outcome_intents(value: object, field: str) -> dict[str, Any]:
    raw = _exact_keys(value, field, {"intent_types"})
    intents = raw["intent_types"]
    if not isinstance(intents, list) or not 1 <= len(intents) <= 8:
        raise LessonsError(f"{field}.intent_types must list 1 to 8 intent names")
    clean = sorted({_text(item, f"{field}.intent_types", limit=64) for item in intents})
    return {"intent_types": clean}


@dataclass(frozen=True)
class _Category:
    validate_input: Callable[[object], dict[str, Any]]
    validate_outcome: Callable[[object, str], dict[str, Any]]


CATEGORIES: dict[str, _Category] = {
    "context_budget": _Category(_input_context_budget, _outcome_context_budget),
    "user_id_validation": _Category(_input_user_id, _outcome_accepted),
    "action_transition": _Category(_input_transition, _outcome_allowed),
    "legacy_status": _Category(_input_status, _outcome_state),
    "intent_route": _Category(_input_text, _outcome_intents),
}


def _category(name: object) -> _Category:
    if not isinstance(name, str) or name not in CATEGORIES:
        raise LessonsError(f"category must be one of {sorted(CATEGORIES)}")
    return CATEGORIES[name]


# ---------------------------------------------------------------------------
# Deterministic evaluators over existing Rex boundaries
# ---------------------------------------------------------------------------


def _eval_context_budget(case_input: Mapping[str, Any]) -> dict[str, Any]:
    from rex.context.budget import conservative_token_count

    return {"tokens": conservative_token_count(_render_segments(case_input["segments"]))}


def _eval_user_id(case_input: Mapping[str, Any]) -> dict[str, Any]:
    try:
        validate_user_id(case_input["user_id"])
    except ValueError:
        return {"accepted": False}
    return {"accepted": True}


def _eval_transition(case_input: Mapping[str, Any]) -> dict[str, Any]:
    from rex.actions.lifecycle import ActionLifecycle, InvalidActionTransition

    lifecycle = ActionLifecycle.create(action_id="lesson-case")
    try:
        for state in case_input["path"]:
            lifecycle.transition(state)
    except InvalidActionTransition as exc:
        raise LessonsError("input.path is not itself a valid lifecycle history") from exc
    try:
        lifecycle.transition(case_input["target"])
    except InvalidActionTransition:
        return {"allowed": False}
    return {"allowed": True}


def _eval_legacy_status(case_input: Mapping[str, Any]) -> dict[str, Any]:
    from rex.actions.lifecycle import lifecycle_from_legacy_status

    snapshot = lifecycle_from_legacy_status(case_input["status"], action_id="lesson-case")
    return {"state": snapshot.state.value}


def _eval_intent(case_input: Mapping[str, Any]) -> dict[str, Any]:
    from rex.intent.router import IntentRouter

    result = IntentRouter().route(case_input["text"])
    return {"intent_type": result.intent_type or "none"}


Evaluator = Callable[[Mapping[str, Any]], dict[str, Any]]

CURRENT_EVALUATORS: dict[str, Evaluator] = {
    "context_budget": _eval_context_budget,
    "user_id_validation": _eval_user_id,
    "action_transition": _eval_transition,
    "legacy_status": _eval_legacy_status,
    "intent_route": _eval_intent,
}


def outcome_matches(category: str, expected: Mapping[str, Any], actual: Mapping[str, Any]) -> bool:
    """Compare an evaluator observation with a case's expected outcome."""
    if category == "context_budget":
        return int(actual["tokens"]) >= int(expected["min_tokens"])
    if category == "intent_route":
        return actual["intent_type"] in expected["intent_types"]
    return dict(actual) == dict(expected)


# ---------------------------------------------------------------------------
# Regression cases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LessonCase:
    """One data-only regression: fixed input and the corrected expected outcome."""

    case_id: str
    category: str
    capability: str
    input: dict[str, Any]
    expected: dict[str, Any]
    evidence_class: str

    @classmethod
    def from_dict(cls, raw: object) -> LessonCase:
        keys = {
            "schema",
            "case_id",
            "category",
            "capability",
            "input",
            "expected",
            "evidence_class",
        }
        data = _exact_keys(raw, "case", keys)
        if data["schema"] != CASE_SCHEMA:
            raise LessonsError(f"case schema must be {CASE_SCHEMA}")
        category = _category(data["category"])
        evidence = data["evidence_class"]
        if evidence not in EVIDENCE_CLASSES:
            raise LessonsError("case evidence_class is not supported")
        return cls(
            case_id=_text(data["case_id"], "case_id", limit=80),
            category=str(data["category"]),
            capability=_text(data["capability"], "capability", limit=80),
            input=category.validate_input(data["input"]),
            expected=category.validate_outcome(data["expected"], "expected"),
            evidence_class=str(evidence),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"schema": CASE_SCHEMA, **asdict(self)}


@dataclass(frozen=True)
class LessonResult:
    case_id: str
    category: str
    passed: bool
    observed: dict[str, Any]


def run_case(case: LessonCase, evaluators: Mapping[str, Evaluator] | None = None) -> LessonResult:
    """Evaluate one case against the current (or an explicitly injected) behavior."""
    table = CURRENT_EVALUATORS if evaluators is None else evaluators
    observed = dict(table[case.category](case.input))
    return LessonResult(
        case_id=case.case_id,
        category=case.category,
        passed=outcome_matches(case.category, case.expected, observed),
        observed=observed,
    )


def load_cases(path: Path | str) -> list[LessonCase]:
    """Read a JSON list of data-only cases; any malformed case refuses the file."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise LessonsError("a lesson case file holds a JSON list")
    cases = [LessonCase.from_dict(item) for item in raw]
    ids = [case.case_id for case in cases]
    if len(set(ids)) != len(ids):
        raise LessonsError("case IDs must be unique")
    return cases


# ---------------------------------------------------------------------------
# Owner-scoped candidate store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MistakeCandidate:
    candidate_id: str
    category: str
    capability: str
    input: dict[str, Any]
    observed: dict[str, Any]
    expected: dict[str, Any]
    app_version: str
    evidence_class: str
    status: str
    created_at: str
    reviewed_at: str | None = None
    redaction_confirmed: bool = False

    def to_case(self) -> LessonCase:
        return LessonCase(
            case_id=f"lesson-{self.candidate_id}",
            category=self.category,
            capability=self.capability,
            input=self.input,
            expected=self.expected,
            evidence_class=self.evidence_class,
        )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _candidate_from_record(raw: object) -> MistakeCandidate:
    keys = set(MistakeCandidate.__dataclass_fields__)
    data = _exact_keys(raw, "stored candidate", keys)
    category = _category(data["category"])
    if data["status"] not in {STATUS_CANDIDATE, STATUS_APPROVED, STATUS_REJECTED}:
        raise LessonsError("stored candidate status is not supported")
    if data["evidence_class"] not in EVIDENCE_CLASSES:
        raise LessonsError("stored candidate evidence_class is not supported")
    uuid.UUID(hex=_text(data["candidate_id"], "candidate_id", limit=32))
    reviewed_at = data["reviewed_at"]
    if reviewed_at is not None:
        reviewed_at = _text(reviewed_at, "reviewed_at", limit=40)
    return MistakeCandidate(
        candidate_id=data["candidate_id"],
        category=data["category"],
        capability=_text(data["capability"], "capability", limit=80),
        input=category.validate_input(data["input"]),
        observed=category.validate_outcome(data["observed"], "observed"),
        expected=category.validate_outcome(data["expected"], "expected"),
        app_version=_text(data["app_version"], "app_version", limit=64),
        evidence_class=data["evidence_class"],
        status=data["status"],
        created_at=_text(data["created_at"], "created_at", limit=40),
        reviewed_at=reviewed_at,
        redaction_confirmed=_bool(data["redaction_confirmed"], "redaction_confirmed"),
    )


class MistakeLessonStore:
    """Private per-owner candidates beneath ``data/users/<owner>/lessons``.

    Every method takes the validated owner explicitly. A candidate ID that
    belongs to another owner is indistinguishable from one that does not
    exist, so lookups cannot reveal another person's records.
    """

    def __init__(self, *, enabled: bool, root_for: Callable[[str], Path] | None = None) -> None:
        self._enabled = enabled is True
        self._root_for = root_for or (lambda owner: user_data_dir(owner) / "lessons")

    @classmethod
    def from_settings(cls, settings: Any) -> MistakeLessonStore:
        return cls(enabled=getattr(settings, "mistake_lessons_enabled", False) is True)

    @property
    def collection_enabled(self) -> bool:
        return self._enabled

    # -- storage --------------------------------------------------------

    def _path(self, owner: str) -> Path:
        root = self._root_for(validate_user_id(owner))
        for item in (root.parent, root, root / "candidates.json"):
            if is_redirected_path(item):
                raise LessonStoreUnreadableError("lesson storage path is redirected")
        return root / "candidates.json"

    def _read(self, path: Path) -> list[MistakeCandidate]:
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("schema") != STORE_SCHEMA:
                raise LessonsError("unexpected store schema")
            records = raw.get("candidates")
            if not isinstance(records, list):
                raise LessonsError("store candidates must be a list")
            return [_candidate_from_record(item) for item in records]
        except (OSError, ValueError) as exc:
            # Never overwrite or partially reuse an untrusted store.
            raise LessonStoreUnreadableError("lesson store is unreadable") from exc

    @staticmethod
    def _write(path: Path, candidates: Sequence[MistakeCandidate]) -> None:
        payload = {"schema": STORE_SCHEMA, "candidates": [asdict(c) for c in candidates]}
        atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")

    # -- public API ----------------------------------------------------

    def record_candidate(
        self,
        owner: str,
        *,
        category: str,
        capability: str,
        case_input: object,
        observed: object,
        expected: object,
        app_version: str,
        evidence_class: str,
    ) -> MistakeCandidate:
        if not self._enabled:
            raise LessonsDisabledError("mistake lesson collection is off")
        kind = _category(category)
        if evidence_class not in EVIDENCE_CLASSES:
            raise LessonsError("evidence_class must be synthetic or owner_reported")
        clean_input = kind.validate_input(case_input)
        clean_observed = kind.validate_outcome(observed, "observed")
        clean_expected = kind.validate_outcome(expected, "expected")
        if clean_observed == clean_expected:
            raise LessonsError("a mistake needs an observed outcome that differs from expected")
        candidate = MistakeCandidate(
            candidate_id=uuid.uuid4().hex,
            category=category,
            capability=_text(capability, "capability", limit=80),
            input=clean_input,
            observed=clean_observed,
            expected=clean_expected,
            app_version=_text(app_version, "app_version", limit=64),
            evidence_class=evidence_class,
            status=STATUS_CANDIDATE,
            created_at=_now(),
        )
        path = self._path(owner)
        with file_transaction(path):
            existing = self._read(path)
            if len(existing) >= MAX_CANDIDATES_PER_OWNER:
                raise LessonsError("the owner's lesson candidate limit is reached")
            self._write(path, [*existing, candidate])
        return candidate

    def list_candidates(self, owner: str) -> list[MistakeCandidate]:
        return self._read(self._path(owner))

    def review(
        self, owner: str, candidate_id: str, *, approve: bool, redaction_confirmed: bool = False
    ) -> MistakeCandidate:
        """Owner decision. Approval requires an explicit redaction confirmation."""
        if approve and redaction_confirmed is not True:
            raise LessonsError("approval requires the owner to confirm the case is redacted")
        path = self._path(owner)
        with file_transaction(path):
            candidates = self._read(path)
            for index, candidate in enumerate(candidates):
                if candidate.candidate_id != candidate_id:
                    continue
                if candidate.status != STATUS_CANDIDATE:
                    raise LessonsError("this candidate was already reviewed")
                decided = replace(
                    candidate,
                    status=STATUS_APPROVED if approve else STATUS_REJECTED,
                    reviewed_at=_now(),
                    redaction_confirmed=bool(approve and redaction_confirmed),
                )
                candidates[index] = decided
                self._write(path, candidates)
                return decided
        raise LessonsError("no such candidate for this owner")

    def approved_cases(self, owner: str, *, repository_safe_only: bool = False) -> list[LessonCase]:
        """Approved regressions. Only synthetic cases may become committed fixtures."""
        cases = [
            c.to_case()
            for c in self.list_candidates(owner)
            if c.status == STATUS_APPROVED and c.redaction_confirmed
        ]
        if repository_safe_only:
            cases = [case for case in cases if case.evidence_class == "synthetic"]
        return cases


def summarize(results: Sequence[LessonResult]) -> dict[str, Any]:
    """Content-free run summary: counts and case IDs only."""
    failed = [r.case_id for r in results if not r.passed]
    return {"total": len(results), "passed": len(results) - len(failed), "failed": failed}


__all__ = [
    "CASE_SCHEMA",
    "CATEGORIES",
    "CURRENT_EVALUATORS",
    "LessonCase",
    "LessonResult",
    "LessonStoreUnreadableError",
    "LessonsDisabledError",
    "LessonsError",
    "MistakeCandidate",
    "MistakeLessonStore",
    "load_cases",
    "outcome_matches",
    "run_case",
    "summarize",
]
