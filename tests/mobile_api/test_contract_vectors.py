"""Cross-repository contract-vector tests.

``contract_vectors.json`` is the shared wire contract for issue #323 — an
identical copy lives in the mobile repository (``tests/contract/``) and both
test suites validate against it, so field-casing drift, ``auth`` vs
``authenticate`` drift, missing required fields, token-in-URL regressions,
client ``user_id`` regressions, and fake ``verified`` statuses fail on
whichever side introduced them.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.check_speech_contract_vectors import CONTRACT_VERSION
from tests.mobile_api.conftest import (
    auth_header,
    create_user,
    login_tokens,
    paired_login_tokens,
    parse_sse_events,
)

VECTORS_PATH = Path(__file__).parent / "contract_vectors.json"
_SNAKE_CASE = re.compile(r"^[a-z][a-z0-9_]*$")


@pytest.fixture(scope="module")
def vectors() -> dict:
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


def _assert_snake_case_keys(value, path: str = "$") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            assert _SNAKE_CASE.fullmatch(key), f"non-snake_case key {key!r} at {path}"
            _assert_snake_case_keys(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _assert_snake_case_keys(child, f"{path}[{index}]")


def _assert_mobile_speech_keys(value: dict) -> None:
    """The shared vector matches the mobile client's historical field casing."""
    assert set(value) == {
        "request_id",
        "transcript",
        "response",
        "status",
        "toolUsed",
        "ttsBase64",
    }


class TestVectorHygiene:
    def test_every_wire_key_is_snake_case(self, vectors) -> None:
        """Only the established mobile speech fields are camelCase."""
        http = dict(vectors["http"])
        voice_response = http.pop("voice_response")
        _assert_snake_case_keys(http)
        _assert_snake_case_keys(vectors["websocket"])
        _assert_mobile_speech_keys(voice_response)

    def test_speech_vectors_match_the_published_s35_contract(self, vectors) -> None:
        """Speech section is the explicitly published wire 2026-09-16.s35.1.

        A voice turn is a conversational reply ("completed"); the action
        vocabulary never applies to it.  Playback carries the producing voice
        and the requested voice, and both speech vectors carry the same
        published 48-byte silent WAV.
        """
        import base64
        import hashlib

        voice_response = vectors["http"]["voice_response"]
        tts_response = vectors["http"]["tts_response"]
        lineage = vectors["contract_lineage"]
        assert lineage["speech_wire_contract_version"] == "2026-09-16.s35.1"
        assert voice_response["status"] == vectors["statuses"]["voice_turn"] == "completed"
        assert voice_response["toolUsed"] is None
        assert set(tts_response) == {"request_id", "audio_url", "voice", "requested_voice"}
        assert tts_response["voice"] and tts_response["requested_voice"]
        mime, payload = tts_response["audio_url"].split(",", 1)
        assert mime.startswith("data:audio/") and mime.endswith(";base64")
        assert payload == voice_response["ttsBase64"]
        audio = base64.b64decode(payload, validate=True)
        assert len(audio) == 48
        assert hashlib.sha256(audio).hexdigest() == lineage["speech_audio_vector_sha256"]
        assert (
            lineage["speech_audio_vector_sha256"]
            == "93bef78ec2fb0694560ab8a8cb26c1d914799f6a11db73335d3e0f74ab3fc2ae"
        )

    def test_conversational_completed_is_distinct_from_action_verification(self, vectors) -> None:
        statuses = vectors["statuses"]
        assert statuses["normal_chat"] == "completed"
        assert statuses["voice_turn"] == "completed"
        # "completed" is also a truthful read-only action outcome, but a
        # conversational reply may never use the mutation/uncertainty statuses.
        for conversational in (statuses["normal_chat"], statuses["voice_turn"]):
            assert conversational not in {"attempted", "verified", "failed", "needs_confirmation"}
        assert "verified" in statuses["action_statuses"]

    def test_combined_revision_preserves_both_lineages(self, vectors) -> None:
        """323.7 security/session/attachment additions survive the S35 merge."""
        lineage = vectors["contract_lineage"]
        assert vectors["contract_version"] == CONTRACT_VERSION
        assert lineage["owner"] == "backend"
        assert lineage["merged_from"] == ["2026-09-25.323.7", "2026-09-16.s35.1"]
        session = vectors["http"]["session_response"]
        for key in (
            "paired",
            "device_id",
            "grant_id",
            "grant_version",
            "desktop_id",
            "scopes",
            "strong_auth_at",
        ):
            assert key in session
        assert vectors["http"]["capabilities_response"]["features"]["attachments"] is True
        strong_auth = vectors["http"]["strong_auth"]
        assert strong_auth["challenge_response"]["transcript_version"] == 2
        assert strong_auth["home_command_response"]["approval_consumed"] is True

    def test_auth_frame_type_is_auth_not_authenticate(self, vectors) -> None:
        assert vectors["websocket"]["auth_frame"]["type"] == "auth"

    def test_ws_url_contains_no_token(self, vectors) -> None:
        url_path = vectors["websocket"]["url_path"]
        assert "?" not in url_path
        assert "token" not in url_path.lower()

    def test_chat_request_has_no_client_identity_fields(self, vectors) -> None:
        for shape in (vectors["http"]["chat_request"], vectors["websocket"]["chat_frame"]):
            for forbidden in ("user_id", "role", "permissions", "risk", "approval"):
                assert forbidden not in shape

    def test_normal_chat_status_is_completed(self, vectors) -> None:
        assert vectors["statuses"]["normal_chat"] == "completed"
        assert vectors["http"]["chat_response"]["status"] == "completed"
        assert vectors["websocket"]["message_done"]["status"] == "completed"

    def test_attachment_contract_is_explicit_and_content_free(self, vectors) -> None:
        attachment = vectors["http"]["attachments"]["upload_response"]["attachment"]
        attachments = vectors["http"]["attachments"]
        assert attachments["upload_path"] == "/mobile/attachments"
        assert attachments["upload_fields"] == [
            "conversation_id",
            "attachment",
        ]
        assert attachments["chat_attachment_ids_max_count"] == 5
        assert attachments["chat_attachment_ids_overflow"] == {
            "http_status": 413,
            "error_code": "PAYLOAD_TOO_LARGE",
        }
        assert set(attachment) == {
            "attachment_id",
            "conversation_id",
            "filename",
            "media_type",
            "size_bytes",
        }
        assert "path" not in attachment
        assert vectors["http"]["chat_request"]["attachment_ids"] == []
        assert vectors["http"]["chat_response"]["attachments"] == []

    def test_close_codes(self, vectors) -> None:
        from rex.mobile_api import websocket as ws

        codes = vectors["websocket"]["close_codes"]
        assert codes["unauthenticated"] == ws.CLOSE_UNAUTHENTICATED == 4401
        assert codes["forbidden"] == ws.CLOSE_FORBIDDEN == 4403
        assert codes["auth_timeout"] == ws.CLOSE_AUTH_TIMEOUT == 4408
        assert codes["rate_limited"] == ws.CLOSE_RATE_LIMITED == 4429


class TestEventBuilderConformance:
    """The backend event builders must produce exactly the vector shapes."""

    def test_token_event(self, vectors) -> None:
        from rex.mobile_api import events as mev

        built = mev.token_event("m", ".")
        assert set(built.keys()) == set(vectors["websocket"]["token"].keys())

    def test_message_done_event(self, vectors) -> None:
        from rex.mobile_api import events as mev

        built = mev.message_done_event("m", "c", "text")
        assert set(built.keys()) == set(vectors["websocket"]["message_done"].keys())
        assert built["status"] == "completed"

    def test_error_event(self, vectors) -> None:
        from rex.mobile_api import events as mev

        built = mev.error_event("BACKEND_UNAVAILABLE", "msg", message_id="m", retryable=True)
        assert set(built.keys()) == set(vectors["websocket"]["error"].keys())

    def test_ack_event(self, vectors) -> None:
        from rex.mobile_api import events as mev

        built = mev.ack_event("m", "2026-07-15T00:00:00+00:00")
        assert set(built.keys()) == set(vectors["websocket"]["ack"].keys())

    def test_auth_ok_event(self, vectors) -> None:
        from rex.mobile_api import events as mev

        user = dict(vectors["websocket"]["auth_ok"]["user"])
        built = mev.auth_ok_event("s", user)
        assert set(built.keys()) == set(vectors["websocket"]["auth_ok"].keys())

    def test_auth_error_event(self, vectors) -> None:
        from rex.mobile_api import events as mev

        built = mev.auth_error_event("AUTH_TOKEN_EXPIRED", "Access token expired.")
        assert set(built.keys()) == set(vectors["websocket"]["auth_error"].keys())

    def test_pong_event(self, vectors) -> None:
        from rex.mobile_api import events as mev

        built = mev.pong_event("2026-07-15T00:00:00+00:00")
        assert set(built.keys()) == set(vectors["websocket"]["pong"].keys())


class TestLiveResponseConformance:
    """Real backend responses carry exactly the documented required fields."""

    def test_login_and_refresh_and_session(self, client, vectors) -> None:
        create_user("james", "pw-123456")
        login_body = login_tokens(client, "james", "pw-123456")
        assert set(login_body.keys()) == set(vectors["http"]["login_response"].keys())
        assert set(login_body["user"].keys()) == set(
            vectors["http"]["login_response"]["user"].keys()
        )
        assert login_body["token_type"] == "Bearer"

        refresh = client.post(
            "/mobile/auth/refresh", json={"refresh_token": login_body["refresh_token"]}
        )
        assert refresh.status_code == 200
        assert set(refresh.get_json().keys()) == set(vectors["http"]["refresh_response"].keys())

        session = client.get(
            "/mobile/auth/session",
            headers=auth_header(refresh.get_json()["access_token"]),
        )
        assert session.status_code == 200
        assert set(session.get_json().keys()) == set(vectors["http"]["session_response"].keys())

    def test_nested_error_envelope(self, client, vectors) -> None:
        response = client.post(
            "/mobile/auth/login",
            json={"username": "ghost", "password": "wrong-pass"},  # pragma: allowlist secret
        )
        assert response.status_code == 401
        body = response.get_json()
        assert set(body.keys()) == {"error"}
        assert set(body["error"].keys()) == set(vectors["http"]["error_envelope"]["error"].keys())

    def test_chat_request_vector_is_accepted_and_response_conforms(self, client, vectors) -> None:
        create_user("james", "pw-123456")
        tokens = paired_login_tokens(client, "james", "pw-123456")
        response = client.post(
            "/mobile/chat",
            json=vectors["http"]["chat_request"],
            headers=auth_header(tokens["access_token"]),
        )
        assert response.status_code == 200
        assert set(response.get_json().keys()) == set(vectors["http"]["chat_response"].keys())

    def test_sse_grammar_conforms(self, client, vectors) -> None:
        create_user("james", "pw-123456")
        tokens = paired_login_tokens(client, "james", "pw-123456")
        chat_request = dict(vectors["http"]["chat_request"])
        chat_request["message_id"] = "5f8f1f2a-9999-4999-8999-999999999999"
        response = client.post(
            "/mobile/chat/stream",
            json=chat_request,
            headers=auth_header(tokens["access_token"]),
        )
        assert response.mimetype == vectors["http"]["sse"]["content_type"]
        events = parse_sse_events(response.data)
        assert events[-1]["type"] in vectors["http"]["sse"]["terminal_events"]
        for event in events:
            _assert_snake_case_keys(event)

    def test_ws_chat_frame_vector_is_accepted(self, client, vectors, services) -> None:
        from rex.mobile_api.websocket import MobileWebSocketServer
        from tests.mobile_api.test_chat_websocket import FakeWs

        create_user("james", "pw-123456")
        tokens = paired_login_tokens(client, "james", "pw-123456")
        auth_frame = dict(vectors["websocket"]["auth_frame"])
        auth_frame["access_token"] = tokens["access_token"]
        ws = FakeWs([json.dumps(auth_frame), json.dumps(vectors["websocket"]["chat_frame"])])
        MobileWebSocketServer(services).handle(ws, "10.1.1.1")
        types = [e["type"] for e in ws.sent]
        assert types[0] == "auth_ok"
        assert "ack" in types
        assert types[-1] == "message_done"
        for event in ws.sent:
            _assert_snake_case_keys(event)

    def test_tts_response_conforms(self, client, vectors) -> None:
        create_user("james", "pw-123456")
        tokens = paired_login_tokens(client, "james", "pw-123456")
        response = client.post(
            "/mobile/tts/playback",
            json={"text": vectors["http"]["tts_request"]["text"]},
            headers=auth_header(tokens["access_token"]),
        )
        assert response.status_code == 200
        assert set(response.get_json().keys()) == set(vectors["http"]["tts_response"].keys())

    def test_voice_response_conforms(self, client, vectors) -> None:
        import io
        import struct
        import wave

        create_user("james", "pw-123456")
        tokens = paired_login_tokens(client, "james", "pw-123456")
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(16_000)
            wav_file.writeframes(struct.pack("<16000h", *([0] * 16_000)))
        response = client.post(
            "/mobile/voice/upload",
            data={
                "audio": (io.BytesIO(buffer.getvalue()), "rec.wav", "audio/wav"),
                "mode": "mobile_voice",
            },
            headers=auth_header(tokens["access_token"]),
            content_type="multipart/form-data",
        )
        assert response.status_code == 200
        assert set(response.get_json().keys()) == set(vectors["http"]["voice_response"].keys())

    def test_limits_bind_backend_tts_size_to_the_native_receive_cap(self, vectors) -> None:
        """R4: the largest backend TTS payload fits the mobile pinned transport."""
        from rex.mobile_api.voice import MAX_TTS_AUDIO_BYTES

        limits = vectors["http"]["limits"]
        assert limits["tts_max_audio_bytes"] == MAX_TTS_AUDIO_BYTES
        assert limits["tts_max_base64_bytes"] == 4 * ((MAX_TTS_AUDIO_BYTES + 2) // 3)
        assert limits["native_max_response_bytes"] >= (
            limits["tts_max_base64_bytes"] + limits["json_metadata_allowance_bytes"]
        )

    def test_captured_responses_match_the_live_gateway(self, client, services, vectors) -> None:
        """The fixture's captured_responses are what the backend actually returns.

        Mobile runs its production parsers over this section, so this is the
        backend half of the cross-repository response test.  To regenerate after
        an intentional change, run
        ``python scripts/check_speech_contract_vectors.py --update-captured``.
        """
        import os

        from tests.mobile_api.contract_capture import capture_contract_responses

        captured = capture_contract_responses(client, services, vectors)
        output = os.environ.get("ASKREX_CONTRACT_CAPTURE_OUTPUT")
        if output:
            # Explicit developer capture into an untracked path; never the fixture.
            Path(output).write_text(json.dumps(captured, indent=2) + "\n", encoding="utf-8")
            return
        assert captured == vectors["captured_responses"]

    def test_captured_workflow_reviews_match_gateway(self, client, services, vectors) -> None:
        import os

        from tests.mobile_api.contract_capture import capture_workflow_reviews

        owner = create_user("james", "pw-123456")
        tokens = paired_login_tokens(
            client, "james", "pw-123456", scopes=["tasks.read", "approvals.read", "workflows.read"]
        )
        captured = capture_workflow_reviews(
            client, services, vectors["http"], owner, auth_header(tokens["access_token"])
        )
        output = os.environ.get("ASKREX_CONTRACT_CAPTURE_OUTPUT")
        if output:
            Path(output).write_text(json.dumps(captured, indent=2) + "\n", encoding="utf-8")
            return
        assert captured == {key: vectors["captured_responses"][key] for key in captured}

    def test_captured_speech_and_chat_statuses_stay_conversational(self, vectors) -> None:
        """A voice turn and a chat reply are "completed", never action statuses."""
        captured = vectors["captured_responses"]
        action_statuses = set(vectors["statuses"]["action_statuses"]) - {"completed"}
        assert captured["voice_upload"]["body"]["status"] == vectors["statuses"]["voice_turn"]
        assert vectors["statuses"]["voice_turn"] == "completed"
        assert captured["chat_http"]["body"]["status"] == "completed"
        assert captured["chat_websocket"]["frames"][-1]["status"] == "completed"
        assert captured["voice_upload"]["body"]["status"] not in action_statuses
        assert set(captured["tts_playback"]["body"]) == {
            "request_id",
            "audio_url",
            "voice",
            "requested_voice",
        }

    def test_capabilities_conform_and_unimplemented_stay_false(self, client, vectors) -> None:
        response = client.get("/mobile/capabilities")
        body = response.get_json()
        vector = vectors["http"]["capabilities_response"]
        assert set(body.keys()) == set(vector.keys())
        assert set(body["features"].keys()) == set(vector["features"].keys())
        assert body["api_version"] == vectors["api_version"]
        for feature in ("live_voice", "approvals", "home_assistant"):
            assert body["features"][feature] is False
        # combined.5: the owner-scoped inbox is a real server path.
        assert body["features"]["notifications"] is True
        assert vector["features"]["notifications"] is True
        assert body["features"]["approval_reviews"] is True
        assert vector["features"]["approval_reviews"] is True

    def test_notification_inbox_responses_conform_to_vector(
        self, client, vectors, services, tmp_path
    ):
        from datetime import UTC, datetime

        from rex.notifications.models import Notification, NotificationStore
        from tests.mobile_api.conftest import auth_header, create_user, paired_login_tokens

        contract = vectors["http"]["notifications"]
        example = contract["list_response"]["notifications"][0]
        services.notifications_db_path = tmp_path / "notifications.db"
        owner = create_user("james", "correct-horse")
        NotificationStore(services.notifications_db_path, owner_user_id=owner).add(
            Notification(
                id=example["id"],
                title=example["title"],
                body=example["body"],
                source="system",
                priority="high",
                created_at=datetime(2026, 11, 22, 12, tzinfo=UTC),
            )
        )
        tokens = paired_login_tokens(
            client, "james", "correct-horse", scopes=[contract["required_scope"]]
        )
        headers = auth_header(tokens["access_token"])
        listed = client.get(contract["list_path"], headers=headers)
        assert listed.get_json() == contract["list_response"]
        assert set(contract["type_values"]) >= {example["type"]}
        read = client.post(contract["read_path"], json=contract["read_request"], headers=headers)
        assert read.get_json() == contract["read_response"]
        bad = client.get(
            f"{contract['list_path']}?limit={contract['max_limit'] + 1}", headers=headers
        )
        assert bad.status_code == contract["errors"]["invalid_cursor_or_limit"]["status"]
