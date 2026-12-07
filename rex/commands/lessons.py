"""Owner CLI for innovation C2 mistake lessons (``rex lessons``).

Every subcommand acts only on the resolved CLI user's private store. Listing
shows metadata, never case inputs. Recording obeys the default-off
``innovations.mistake_lessons`` flag; review and running approved regressions
keep working when it is off.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

_NO_USER_MSG = (
    "Error: No active user for lessons.\n"
    "Set one with: rex identify --user <id>\n"
    "Or pass one explicitly: rex lessons ... --user <id>"
)


def _store():
    from rex.config import settings
    from rex.lessons import MistakeLessonStore

    return MistakeLessonStore.from_settings(settings)


def _user(args: argparse.Namespace) -> str | None:
    from rex.commands._helpers import _resolve_cli_user

    try:
        return _resolve_cli_user(args)
    except ValueError as exc:
        print(f"Error: {exc}")
        return None


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("askrex-assistant")
    except Exception:
        return "unknown"


def cmd_lessons(args: argparse.Namespace) -> int:
    from rex.lessons import LessonsError, load_cases, run_case, summarize

    user_id = _user(args)
    if user_id is None:
        print(_NO_USER_MSG)
        return 1
    store = _store()
    command = getattr(args, "lessons_command", None) or "list"
    try:
        if command == "list":
            candidates = store.list_candidates(user_id)
            if not candidates:
                print("No mistake candidates.")
            for c in candidates:
                print(
                    f"{c.candidate_id}  {c.status:<9}  {c.category:<18}  "
                    f"{c.evidence_class:<14}  {c.capability}"
                )
            return 0
        if command == "add":
            raw = json.loads(Path(args.file).read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise LessonsError("the candidate file holds one JSON object")
            keys = {"category", "capability", "input", "observed", "expected", "evidence_class"}
            if set(raw) != keys:
                raise LessonsError(f"the candidate file must contain exactly {sorted(keys)}")
            candidate = store.record_candidate(
                user_id,
                category=raw["category"],
                capability=raw["capability"],
                case_input=raw["input"],
                observed=raw["observed"],
                expected=raw["expected"],
                app_version=_version(),
                evidence_class=raw["evidence_class"],
            )
            print(
                f"Saved candidate {candidate.candidate_id} for review. It is not a regression yet."
            )
            return 0
        if command == "review":
            if args.approve and not args.confirm_redacted:
                print("Error: approving needs --confirm-redacted after you have checked the case.")
                return 1
            decided = store.review(
                user_id,
                args.candidate_id,
                approve=bool(args.approve),
                redaction_confirmed=bool(args.confirm_redacted),
            )
            print(f"Candidate {decided.candidate_id} is now {decided.status}.")
            return 0
        if command == "run":
            cases = store.approved_cases(user_id)
            if args.fixtures:
                cases = [*cases, *load_cases(args.fixtures)]
            results = [run_case(case) for case in cases]
            summary = summarize(results)
            print(f"{summary['passed']} of {summary['total']} lesson cases passed.")
            for case_id in summary["failed"]:
                print(f"FAILED {case_id}")
            return 0 if not summary["failed"] else 1
    except (LessonsError, OSError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1
    print(f"Error: unknown lessons command {command!r}")
    return 1


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register ``rex lessons`` and its owner-only subcommands."""
    parser = subparsers.add_parser(
        "lessons",
        help="Review mistakes and run them as regression checks",
        description=(
            "Owner-private mistake candidates (innovation C2). Recording needs "
            "innovations.mistake_lessons set to true."
        ),
    )
    commands = parser.add_subparsers(
        title="lessons commands", dest="lessons_command", metavar="COMMAND"
    )

    listing = commands.add_parser("list", help="List your mistake candidates")
    listing.add_argument("--user", type=str, help="User ID whose candidates to list")

    add = commands.add_parser("add", help="Save a candidate from a JSON file for review")
    add.add_argument("file", help="JSON object with category, capability, input, observed, ...")
    add.add_argument("--user", type=str, help="User ID who owns the candidate")

    review = commands.add_parser("review", help="Approve or reject one candidate")
    review.add_argument("candidate_id")
    decision = review.add_mutually_exclusive_group(required=True)
    decision.add_argument("--approve", action="store_true")
    decision.add_argument("--reject", action="store_true")
    review.add_argument(
        "--confirm-redacted",
        action="store_true",
        help="Confirm the case holds no private content before approving",
    )
    review.add_argument("--user", type=str, help="User ID who owns the candidate")

    run = commands.add_parser("run", help="Run your approved lesson cases")
    run.add_argument("--fixtures", type=str, help="Also run a JSON file of synthetic cases")
    run.add_argument("--user", type=str, help="User ID whose approved cases to run")

    for sub in (parser, listing, add, review, run):
        sub.set_defaults(func=cmd_lessons)
