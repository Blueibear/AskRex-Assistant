"""Check (and optionally synchronize) the backend-owned mobile contract fixture.

``tests/mobile_api/contract_vectors.json`` is the single backend-owned wire
contract shared with the AskRex mobile repository.  Revision
``2026-11-30.combined.13`` (built on ``2026-11-20.combined.1``) merges the 323.7 session/pairing, attachment and
strong-auth additions with the explicitly published S35 speech contract
(wire ``2026-09-16.s35.1``).

Usage (from the backend repository root)::

    python scripts/check_speech_contract_vectors.py                 # validate
    python scripts/check_speech_contract_vectors.py --no-doc        # skip doc check
    python scripts/check_speech_contract_vectors.py --update-captured
    python scripts/check_speech_contract_vectors.py --mobile-repo ../AskRex-Mobile
    python scripts/check_speech_contract_vectors.py --mobile-repo ../AskRex-Mobile --sync

``--update-captured`` regenerates ``captured_responses`` from the real gateway
via the contract test and rewrites the fixture.  ``--sync`` copies the fixture
byte-for-byte to both mobile locations and rewrites the mobile published hash.
Both are explicit developer actions; tests never write tracked files.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "mobile_api" / "contract_vectors.json"
DOC = ROOT / "docs" / "voice" / "S35_MOBILE_GATEWAY_SPEECH_CONTRACT.md"
CONTRACT_VERSION = "2026-11-30.combined.13"
SPEECH_WIRE_VERSION = "2026-09-16.s35.1"
AUDIO_SHA256 = "93bef78ec2fb0694560ab8a8cb26c1d914799f6a11db73335d3e0f74ab3fc2ae"
MOBILE_COPIES = ("tests/contract/contract_vectors.json", "tests/mobile_api/contract_vectors.json")
MOBILE_HASH = "tests/mobile_api/contract_vectors.sha256"
CAPTURE_TEST = (
    "tests/mobile_api/test_contract_vectors.py::TestLiveResponseConformance::"
    "test_captured_responses_match_the_live_gateway"
)


def canonical_bytes(vectors: dict) -> bytes:
    return (json.dumps(vectors, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def check_vectors(vectors: dict, raw: bytes) -> list[str]:
    errors: list[str] = []
    if vectors.get("contract_version") != CONTRACT_VERSION:
        errors.append(f"contract_version must be {CONTRACT_VERSION}")
    lineage = vectors.get("contract_lineage") or {}
    if lineage.get("speech_wire_contract_version") != SPEECH_WIRE_VERSION:
        errors.append(
            f"contract_lineage.speech_wire_contract_version must be {SPEECH_WIRE_VERSION}"
        )
    if lineage.get("merged_from") != ["2026-09-25.323.7", SPEECH_WIRE_VERSION]:
        errors.append("contract_lineage.merged_from must list 323.7 and s35.1")
    statuses = vectors.get("statuses", {})
    if statuses.get("normal_chat") != "completed" or statuses.get("voice_turn") != "completed":
        errors.append("normal_chat and voice_turn statuses must be the conversational 'completed'")
    http = vectors.get("http", {})
    voice = http.get("voice_response", {})
    tts = http.get("tts_response", {})
    if set(voice) - {"ttsBase64"} != {"request_id", "transcript", "response", "status", "toolUsed"}:
        errors.append(
            "http.voice_response must be request_id, transcript, response, status, toolUsed (+ttsBase64)"
        )
    if voice.get("status") != "completed":
        errors.append(
            "http.voice_response.status must be 'completed' (a voice turn is not an action)"
        )
    if set(tts) != {"request_id", "audio_url", "voice", "requested_voice"}:
        errors.append("http.tts_response must be request_id, audio_url, voice, requested_voice")
    for label, payload in (
        ("ttsBase64", voice.get("ttsBase64", "")),
        ("audio_url", str(tts.get("audio_url", "")).partition(",")[2]),
    ):
        try:
            audio = base64.b64decode(payload, validate=True)
        except ValueError:
            errors.append(f"{label} is not valid base64")
            continue
        if hashlib.sha256(audio).hexdigest() != AUDIO_SHA256:
            errors.append(f"{label} must carry the published S35 audio vector")
    limits = http.get("limits") or {}
    max_audio = limits.get("tts_max_audio_bytes")
    if max_audio != 10 * 1024 * 1024:
        errors.append("http.limits.tts_max_audio_bytes must equal backend MAX_TTS_AUDIO_BYTES")
    elif limits.get("tts_max_base64_bytes") != 4 * ((max_audio + 2) // 3):
        errors.append("http.limits.tts_max_base64_bytes must be 4 * ceil(raw / 3)")
    elif limits.get("native_max_response_bytes", 0) < (
        limits["tts_max_base64_bytes"] + limits.get("json_metadata_allowance_bytes", 0)
    ):
        errors.append("http.limits.native_max_response_bytes must fit base64 audio plus metadata")
    for section in ("session_response", "attachments", "strong_auth"):
        if section not in http:
            errors.append(f"http.{section} (323.7 addition) is missing")
    if "captured_responses" not in vectors:
        errors.append("captured_responses is missing")
    if lf(raw) != canonical_bytes(vectors):
        errors.append("fixture must be canonical LF JSON (indent 2) with one trailing newline")
    return errors


def check_doc() -> list[str]:
    text = DOC.read_text(encoding="utf-8")
    needed = (CONTRACT_VERSION, SPEECH_WIRE_VERSION, '"status": "completed"', "requested_voice")
    return [f"{DOC.name} does not mention {item}" for item in needed if item not in text]


def update_captured(vectors: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="askrex-contract-capture-") as tmp:
        output = Path(tmp) / "captured.json"
        env = dict(os.environ, ASKREX_CONTRACT_CAPTURE_OUTPUT=str(output))
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", CAPTURE_TEST]
        result = subprocess.run(command, cwd=ROOT, env=env, check=False)  # noqa: S603
        if result.returncode != 0 or not output.exists():
            raise SystemExit("capture test failed; fixture not changed")
        vectors["captured_responses"] = json.loads(output.read_text(encoding="utf-8"))
    return vectors


def mobile_hash(data: bytes) -> str:
    return hashlib.sha256(lf(data)).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the backend-owned mobile contract fixture.")
    parser.add_argument("--vectors", type=Path, default=FIXTURE)
    parser.add_argument("--no-doc", action="store_true")
    parser.add_argument("--update-captured", action="store_true")
    parser.add_argument("--mobile-repo", type=Path)
    parser.add_argument("--sync", action="store_true")
    args = parser.parse_args(argv)

    raw = args.vectors.read_bytes()
    vectors = json.loads(raw)
    if args.update_captured:
        vectors = update_captured(vectors)
        args.vectors.write_bytes(canonical_bytes(vectors))
        raw = args.vectors.read_bytes()
        print("captured_responses regenerated from the live gateway")

    errors = check_vectors(vectors, raw)
    if not args.no_doc:
        errors += check_doc()

    if args.mobile_repo is not None:
        canonical = canonical_bytes(vectors)
        if args.sync and not errors:
            for relative in MOBILE_COPIES:
                (args.mobile_repo / relative).write_bytes(canonical)
            # Bytes, not text mode: Windows text mode would write CRLF.
            (args.mobile_repo / MOBILE_HASH).write_bytes(
                f"{mobile_hash(canonical)}  contract_vectors.json\n".encode("ascii")
            )
            print(f"synchronized {len(MOBILE_COPIES)} mobile copies and the published hash")
        for relative in MOBILE_COPIES:
            copy = args.mobile_repo / relative
            if not copy.exists() or lf(copy.read_bytes()) != canonical:
                errors.append(f"mobile {relative} differs from the backend fixture")
        hash_file = args.mobile_repo / MOBILE_HASH
        published = hash_file.read_text(encoding="utf-8").split()[0] if hash_file.exists() else ""
        if published != mobile_hash(canonical):
            errors.append(f"mobile {MOBILE_HASH} does not match the backend fixture")

    if errors:
        print(f"Contract drift in {args.vectors}:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(
        f"Contract vectors OK: {CONTRACT_VERSION} (speech {SPEECH_WIRE_VERSION}); "
        f"lf sha256 {mobile_hash(raw)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
