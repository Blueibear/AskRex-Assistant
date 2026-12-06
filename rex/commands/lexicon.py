"""Owner CLI for the innovation C6 spoken-name lexicon (``rex lexicon``).

Every subcommand acts only on the resolved CLI user's private lexicon. ``test``
previews what a voice turn would do to a typed phrase; it changes nothing and
works whether or not ``innovations.phonetic_lexicon`` is enabled.
"""

from __future__ import annotations

import argparse

_NO_USER_MSG = (
    "Error: No active user for the lexicon.\n"
    "Set one with: rex identify --user <id>\n"
    "Or pass one explicitly: rex lexicon ... --user <id>"
)


def _store():
    from rex.voice.lexicon import SpokenLexiconStore

    return SpokenLexiconStore()


def _user(args: argparse.Namespace) -> str | None:
    from rex.commands._helpers import _resolve_cli_user

    try:
        return _resolve_cli_user(args)
    except ValueError as exc:
        print(f"Error: {exc}")
        return None


def _aliases(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def cmd_lexicon(args: argparse.Namespace) -> int:
    from rex.voice.lexicon import LexiconError, apply_lexicon

    user_id = _user(args)
    if user_id is None:
        print(_NO_USER_MSG)
        return 1
    store = _store()
    command = getattr(args, "lexicon_command", None) or "list"
    try:
        if command == "list":
            entries = store.list_entries(user_id)
            if not entries:
                print("No lexicon entries.")
            for e in entries:
                expiry = f"  expires {e.expires_at}" if e.expires_at else ""
                print(f"{e.entry_id}  {e.domain:<8}  {e.canonical}: {', '.join(e.aliases)}{expiry}")
            return 0
        if command == "add":
            entry = store.add(
                user_id,
                canonical=args.canonical,
                aliases=_aliases(args.heard),
                domain=args.domain,
                expires_at=args.expires_at,
            )
            print(f"Added {entry.canonical} ({entry.entry_id}).")
            return 0
        if command == "update":
            entry = store.update(
                user_id,
                args.entry_id,
                aliases=_aliases(args.heard) if args.heard is not None else None,
                domain=args.domain,
            )
            print(f"Updated {entry.canonical}.")
            return 0
        if command == "remove":
            store.remove(user_id, args.entry_id)
            print("Removed.")
            return 0
        if command == "test":
            result = apply_lexicon(args.phrase, store.list_entries(user_id))
            print(f"Result: {result.text}")
            for match in result.matches:
                outcome = "corrected" if match.applied else f"suggestion only ({match.reason})"
                print(f"  {match.heard!r} -> {match.canonical}: {outcome}")
            if not result.matches:
                print("  No lexicon terms heard.")
            return 0
    except (LexiconError, OSError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1
    print(f"Error: unknown lexicon command {command!r}")
    return 1


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register ``rex lexicon`` and its owner-only subcommands."""
    from rex.voice.lexicon import DOMAINS

    parser = subparsers.add_parser(
        "lexicon",
        help="Manage words Rex often mishears in your voice requests",
        description=(
            "Owner-private spoken-name lexicon (innovation C6). Voice turns use it only "
            "when innovations.phonetic_lexicon is true."
        ),
    )
    commands = parser.add_subparsers(
        title="lexicon commands", dest="lexicon_command", metavar="COMMAND"
    )

    listing = commands.add_parser("list", help="List your entries")
    listing.add_argument("--user", type=str, help="User ID whose lexicon to use")

    add = commands.add_parser("add", help="Add a word and how it is misheard")
    add.add_argument("canonical", help="Correct spelling, for example Nasteeshirts")
    add.add_argument("heard", help="Comma-separated misheard forms, for example 'nasty shirts'")
    add.add_argument("--domain", choices=sorted(DOMAINS), default="other")
    add.add_argument("--expires-at", type=str, default=None, help="ISO time with a zone")
    add.add_argument("--user", type=str, help="User ID whose lexicon to use")

    update = commands.add_parser("update", help="Change an entry's misheard forms or domain")
    update.add_argument("entry_id")
    update.add_argument("--heard", type=str, default=None)
    update.add_argument("--domain", choices=sorted(DOMAINS), default=None)
    update.add_argument("--user", type=str, help="User ID whose lexicon to use")

    remove = commands.add_parser("remove", help="Delete an entry")
    remove.add_argument("entry_id")
    remove.add_argument("--user", type=str, help="User ID whose lexicon to use")

    test = commands.add_parser("test", help="Preview the lexicon on a typed phrase")
    test.add_argument("phrase")
    test.add_argument("--user", type=str, help="User ID whose lexicon to use")

    for sub in (parser, listing, add, update, remove, test):
        sub.set_defaults(func=cmd_lexicon)
