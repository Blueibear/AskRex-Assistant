"""Innovation C6: owner-scoped spoken-name lexicon (synthetic text evaluation)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from rex.voice import lexicon as lexicon_module
from rex.voice.lexicon import (
    LexiconError,
    LexiconUnreadableError,
    SpokenLexiconStore,
    apply_lexicon,
)
from tests.test_assistant_latency import _assistant, _Settings


def _store(tmp_path: Path) -> SpokenLexiconStore:
    return SpokenLexiconStore(root_for=lambda owner: tmp_path / owner / "lexicon")


@pytest.fixture
def entries(tmp_path: Path):
    store = _store(tmp_path)
    store.add("james", canonical="AskRex", aliases=["ask rex", "ask wrecks"], domain="product")
    store.add(
        "james",
        canonical="Nasteeshirts",
        aliases=["nasty shirts", "nasty t shirts"],
        domain="business",
    )
    store.add(
        "james", canonical="Popcustoms", aliases=["pop customs", "pop costumes"], domain="business"
    )
    store.add("james", canonical="Plex", aliases=["plecks"], domain="product")
    store.add("james", canonical="ComfyUI", aliases=["comfy you eye"], domain="product")
    return store.list_entries("james")


DIFFICULT = [
    ("open ask rex settings", "open AskRex settings"),
    ("is ask wrecks running", "is AskRex running"),
    ("show nasty shirts orders", "show Nasteeshirts orders"),
    ("summarize nasty t shirts traffic", "summarize Nasteeshirts traffic"),
    ("check pop customs status", "check Popcustoms status"),
    ("sync pop costumes catalog", "sync Popcustoms catalog"),
    ("play jazz on plecks", "play jazz on Plex"),
    ("why did comfy you eye fail", "why did ComfyUI fail"),
    ("Ask Rex, what can you do", "AskRex, what can you do"),
    ("update the nasty shirts product copy", "update the Nasteeshirts product copy"),
    ("compare pop customs and nasty shirts", "compare Popcustoms and Nasteeshirts"),
    ("restart comfy you eye", "restart ComfyUI"),
    ("what is new in plecks", "what is new in Plex"),
    ("draft a post for nasty shirts", "draft a post for Nasteeshirts"),
    ("ask   rex   help", "AskRex   help"),
    ("list pop costumes designs", "list Popcustoms designs"),
    ("pause plecks", "pause Plex"),
    ("open the ask wrecks dashboard", "open the AskRex dashboard"),
    ("queue a comfy you eye job", "queue a ComfyUI job"),
    ("tag new nasty t shirts listings", "tag new Nasteeshirts listings"),
]

ADVERSARIAL = [
    "ask the rest of the family",
    "rex ask me later",
    "these shirts are nasty",
    "a nasty shirt stain",
    "pop the custom order",
    "popular costumes for halloween",
    "the flex cable is loose",
    "comfy chairs for you",
    "ask rexford about dinner",
    "my nastiest shirts",
    "pop customs house",  # contains an alias but stays intended below
    "plex",
    "turn on the kitchen lights",
    "custom pop songs",
    "wrecks on the highway",
    "eye drops for you",
    "ask everyone at dinner",
    "nasty weather today",
    "costume party",
    "pleck the strings",
]


def test_twenty_misheard_phrases_are_corrected(entries) -> None:
    hits = sum(apply_lexicon(heard, entries).text == want for heard, want in DIFFICULT)
    assert hits == len(DIFFICULT) == 20


def test_similar_ordinary_phrases_get_no_false_substitutions(entries) -> None:
    ordinary = [p for p in ADVERSARIAL if p != "pop customs house"]
    false = [p for p in ordinary if apply_lexicon(p, entries).text != p]
    assert len(ADVERSARIAL) == 20 and false == []
    # A genuine alias inside ordinary words is still corrected; that is reported, not hidden.
    assert apply_lexicon("pop customs house", entries).applied == 1


@pytest.mark.parametrize(
    ("heard", "reason"),
    [
        ("order 50 nasty shirts", "near_number"),
        ("don't open ask rex", "near_negation"),
        ("my ask rex password is", "near_credential"),
        ("email ask rex at me@example.com", "near_credential"),
        ("unlock the door for ask rex", "sensitive_target"),
    ],
)
def test_unsafe_contexts_only_suggest(entries, heard: str, reason: str) -> None:
    result = apply_lexicon(heard, entries)
    assert result.text == heard
    assert [m.reason for m in result.matches] == [reason]
    assert result.suggested == 1 and result.applied == 0


def test_people_and_ambiguous_aliases_only_suggest(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add("james", canonical="Siobhan", aliases=["shiv on"], domain="person")
    store.add("james", canonical="Kitchen Hub", aliases=["kitchen up"], domain="device")
    store.add("james", canonical="Kitchen Pub", aliases=["kitchen up"], domain="place")
    entries = store.list_entries("james")
    person = apply_lexicon("call shiv on", entries)
    assert person.text == "call shiv on" and person.matches[0].reason == "person_name"
    ambiguous = apply_lexicon("open kitchen up", entries)
    assert ambiguous.text == "open kitchen up"
    assert ambiguous.matches[0].reason == "ambiguous_alias"


def test_expired_entries_do_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    store.add("james", canonical="Plex", aliases=["plecks"], domain="product", expires_at=past)
    assert apply_lexicon("pause plecks", store.list_entries("james")).text == "pause plecks"


def test_entries_are_private_validated_and_bounded(tmp_path: Path) -> None:
    store = _store(tmp_path)
    entry = store.add("james", canonical="AskRex", aliases=["ask rex"], domain="product")
    assert store.list_entries("cole") == []
    with pytest.raises(LexiconError, match="no such entry"):
        store.remove("cole", entry.entry_id)
    with pytest.raises(LexiconError, match="no such entry"):
        store.update("cole", entry.entry_id, aliases=["x ray"])
    updated = store.update("james", entry.entry_id, aliases=["ask wrecks"])
    assert updated.aliases == ("ask wrecks",)
    for bad in (
        {"canonical": "Ask1", "aliases": ["a"], "domain": "product"},
        {"canonical": "AskRex", "aliases": [], "domain": "product"},
        {"canonical": "AskRex", "aliases": ["askrex"], "domain": "product"},
        {"canonical": "AskRex", "aliases": ["ask rex"], "domain": "secret"},
        {"canonical": "AskRex", "aliases": ["ask\nrex"], "domain": "product"},
        {"canonical": "AskRex", "aliases": ["a"] * 9, "domain": "product"},
        {"canonical": "AskRex", "aliases": ["a"], "domain": "product", "expires_at": "2026-12-01"},
    ):
        with pytest.raises(LexiconError):
            store.add("james", **bad)
    with pytest.raises(ValueError):
        store.list_entries("../james")
    store.remove("james", entry.entry_id)
    assert store.list_entries("james") == []


def test_unreadable_lexicon_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "james" / "lexicon" / "terms.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": "other", "entries": []}), encoding="utf-8")
    store = _store(tmp_path)
    with pytest.raises(LexiconUnreadableError):
        store.add("james", canonical="Plex", aliases=["plecks"], domain="product")
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == "other"


@dataclass
class _LexiconSettings(_Settings):
    phonetic_lexicon_enabled: bool = True


def _turn_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, enabled: bool):
    monkeypatch.setattr(lexicon_module, "user_data_dir", lambda owner: tmp_path / owner)
    SpokenLexiconStore().add(
        "benchmark", canonical="Nasteeshirts", aliases=["nasty shirts"], domain="business"
    )
    assistant = _assistant(monkeypatch)
    assistant._settings = _LexiconSettings(phonetic_lexicon_enabled=enabled)
    seen: list[str] = []

    class _Dispatcher:
        async def dispatch(self, intent, context, transcript, **kwargs):
            seen.append(transcript)
            return SimpleNamespace(response="Done looking.", model_generated=False)

    monkeypatch.setattr(assistant, "_get_or_create_action_dispatcher", lambda: _Dispatcher())
    return assistant, seen


def test_voice_turn_uses_the_owner_lexicon(monkeypatch, tmp_path: Path) -> None:
    assistant, seen = _turn_harness(monkeypatch, tmp_path, enabled=True)
    asyncio.run(assistant.generate_reply("show nasty shirts orders", voice_mode=True))
    asyncio.run(assistant.generate_reply("show nasty shirts orders"))  # typed text untouched
    asyncio.run(
        assistant.generate_reply("show nasty shirts orders", voice_mode=True, active_user_id="cole")
    )
    assert seen == [
        "show Nasteeshirts orders",
        "show nasty shirts orders",
        "show nasty shirts orders",
    ]


def test_flag_off_leaves_voice_transcripts_alone(monkeypatch, tmp_path: Path) -> None:
    assistant, seen = _turn_harness(monkeypatch, tmp_path, enabled=False)
    asyncio.run(assistant.generate_reply("show nasty shirts orders", voice_mode=True))
    assert seen == ["show nasty shirts orders"]


def _cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *argv: str) -> int:
    from rex import cli
    from rex.commands import lexicon as lexicon_cmd

    monkeypatch.setattr(lexicon_cmd, "_store", lambda: _store(tmp_path))
    args = cli.create_parser().parse_args(["lexicon", *argv])
    return args.func(args)


def test_cli_owner_manages_and_previews_the_lexicon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add = ("add", "Nasteeshirts", "nasty shirts, nasty t shirts", "--domain", "business")
    assert _cli(monkeypatch, tmp_path, *add, "--user", "james") == 0
    (entry,) = _store(tmp_path).list_entries("james")
    assert entry.aliases == ("nasty shirts", "nasty t shirts")

    capsys.readouterr()
    assert _cli(monkeypatch, tmp_path, "test", "show nasty shirts orders", "--user", "james") == 0
    out = capsys.readouterr().out
    assert "Result: show Nasteeshirts orders" in out and "corrected" in out
    assert _cli(monkeypatch, tmp_path, "test", "order 5 nasty shirts", "--user", "james") == 0
    out = capsys.readouterr().out
    assert "Result: order 5 nasty shirts" in out and "near_number" in out
    assert _cli(monkeypatch, tmp_path, "test", "show nasty shirts", "--user", "cole") == 0
    assert "No lexicon terms heard" in capsys.readouterr().out

    eid = entry.entry_id
    assert _cli(monkeypatch, tmp_path, "remove", eid, "--user", "cole") == 1
    assert (
        _cli(monkeypatch, tmp_path, "update", eid, "--heard", "nasty tees", "--user", "james") == 0
    )
    assert _store(tmp_path).list_entries("james")[0].aliases == ("nasty tees",)
    assert _cli(monkeypatch, tmp_path, "add", "Bad1", "x", "--user", "james") == 1
    assert _cli(monkeypatch, tmp_path, "list", "--user", "../james") == 1
    assert _cli(monkeypatch, tmp_path, "remove", eid, "--user", "james") == 0
    assert _store(tmp_path).list_entries("james") == []


def test_config_flag_is_strictly_opt_in() -> None:
    from rex.config import AppConfig, load_config

    assert AppConfig().phonetic_lexicon_enabled is False
    base = {"models": {"llm_provider": "transformers", "llm_model": "sshleifer/tiny-gpt2"}}
    for value, expected in ((True, True), ("true", False), (1, False), (None, False)):
        cfg = load_config(
            json_config={**base, "innovations": {"phonetic_lexicon": value}}, reload=True
        )
        assert cfg.phonetic_lexicon_enabled is expected
