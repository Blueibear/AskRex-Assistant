"""Capture actual mobile-gateway responses for the shared contract fixture.

``contract_vectors.json`` carries a ``captured_responses`` section produced by
the real Flask gateway (with the test-suite fake STT/TTS/chat adapters), not
hand-written examples.  The backend test regenerates it in memory and fails on
any drift; the mobile repository runs its production parsers over the same
captured bodies, so a backend response that a mobile parser would reject fails
in CI on the mobile side as well.

Volatile values are normalized deterministically:

* every UUID becomes a stable synthetic v4-shaped UUID in order of first
  appearance, preserving equality relationships across responses;
* every ISO-8601 timestamp becomes a fixed instant.

Regenerate the fixture section with
``python scripts/check_speech_contract_vectors.py --update-captured`` (an
explicit developer action; tests never write tracked files).
"""

from __future__ import annotations

import io
import json
import re
import struct
import wave
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
TIMESTAMP_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
)
FIXED_TIMESTAMP = "2026-07-15T12:00:00+00:00"
CAPTURE_SCOPES = [
    "chat.send",
    "attachments.upload",
    "voice.use",
    "tasks.read",
    "approvals.read",
    "audit.read",
    "settings.read",
    "workflows.read",
]
CAPTURE_SSE_MESSAGE_ID = "5f8f1f2a-9999-4999-8999-999999999999"
CAPTURE_WS_MESSAGE_ID = "5f8f1f2a-8888-4888-8888-888888888888"


class _Normalizer:
    def __init__(self) -> None:
        self._uuids: dict[str, str] = {}

    def _uuid(self, match: re.Match[str]) -> str:
        original = match.group(0).lower()
        if original not in self._uuids:
            index = len(self._uuids) + 1
            self._uuids[original] = f"00000000-0000-4000-8000-{index:012d}"
        return self._uuids[original]

    def text(self, value: str) -> str:
        value = UUID_PATTERN.sub(self._uuid, value)
        return TIMESTAMP_PATTERN.sub(FIXED_TIMESTAMP, value)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            return {key: self.value(item) for key, item in value.items()}
        return value


def _wav_bytes() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16_000)
        wav_file.writeframes(struct.pack("<16000h", *([0] * 16_000)))
    return buffer.getvalue()


def capture_contract_responses(client: Any, services: Any, vectors: dict) -> dict:
    """Drive the real gateway with the fixture's request vectors."""
    from uuid import UUID

    from rex.context.location_policy import LocationGrantStore
    from rex.context.privacy import ContextPrivacyPreferenceStore, ContextPrivacyService
    from rex.context.source_policy import ContextSourcePolicyStore
    from rex.knowledge_base import KnowledgeBase
    from rex.mobile_api.routes.audit_history import record_home_outcome
    from rex.mobile_api.websocket import MobileWebSocketServer
    from rex.reminder_service import ReminderService
    from rex.scheduler import Scheduler
    from tests.mobile_api.conftest import auth_header, create_user, paired_login_tokens
    from tests.mobile_api.test_chat_websocket import FakeWs

    # The suite's fake chat echoes the random user ID, which streaming splits
    # across token chunks where it cannot be normalized.  Use a fixed reply so
    # every transport carries the same deterministic text.
    services.chat_service._reply = lambda message, user_id: f"Rex heard: {message}"
    owner = create_user("james", "pw-123456")
    tokens = paired_login_tokens(client, "james", "pw-123456", scopes=CAPTURE_SCOPES)
    headers = auth_header(tokens["access_token"])
    http = vectors["http"]
    captured: dict[str, Any] = {}

    chat = client.post("/mobile/chat", json=http["chat_request"], headers=headers)
    captured["chat_http"] = {"http_status": chat.status_code, "body": chat.get_json()}

    sse_request = dict(http["chat_request"], message_id=CAPTURE_SSE_MESSAGE_ID)
    sse = client.post("/mobile/chat/stream", json=sse_request, headers=headers)
    captured["chat_sse"] = {
        "http_status": sse.status_code,
        "content_type": sse.mimetype,
        "body_text": sse.get_data(as_text=True),
    }

    auth_frame = dict(vectors["websocket"]["auth_frame"], access_token=tokens["access_token"])
    chat_frame = dict(vectors["websocket"]["chat_frame"], message_id=CAPTURE_WS_MESSAGE_ID)
    ws = FakeWs([json.dumps(auth_frame), json.dumps(chat_frame)])
    MobileWebSocketServer(services).handle(ws, "10.1.1.1")
    captured["chat_websocket"] = {"frames": ws.sent}

    conversation_id = http["chat_request"]["conversation_id"]
    upload = client.post(
        http["attachments"]["upload_path"],
        data={
            "conversation_id": conversation_id,
            "attachment": (io.BytesIO(b"private note"), "note.txt", "text/plain"),
        },
        headers=headers,
        content_type="multipart/form-data",
    )
    captured["attachment_upload"] = {
        "http_status": upload.status_code,
        "conversation_id": conversation_id,
        "body": upload.get_json(),
    }

    voice = client.post(
        "/mobile/voice/upload",
        data={"audio": (io.BytesIO(_wav_bytes()), "rec.wav", "audio/wav"), "mode": "mobile_voice"},
        headers=headers,
        content_type="multipart/form-data",
    )
    captured["voice_upload"] = {"http_status": voice.status_code, "body": voice.get_json()}

    tts = client.post(
        "/mobile/tts/playback", json={"text": http["tts_request"]["text"]}, headers=headers
    )
    captured["tts_playback"] = {"http_status": tts.status_code, "body": tts.get_json()}

    tts_error = client.post(
        "/mobile/tts/playback",
        json={"text": http["tts_request"]["text"], "voice": "not-a-real-voice"},
        headers=headers,
    )
    captured["tts_unknown_voice_error"] = {
        "http_status": tts_error.status_code,
        "body": tts_error.get_json(),
    }

    status = client.get("/mobile/status")
    captured["status"] = {"http_status": status.status_code, "body": status.get_json()}

    reminders = http["reminders"]
    sample = reminders["list_response"]["reminders"][0]
    services.reminders_path = services.db_path.parent / "capture-reminders.json"
    with patch.object(ReminderService, "_ensure_scheduler_job"):
        ReminderService(services.reminders_path).create_reminder(
            owner,
            sample["title"],
            datetime.fromisoformat(sample["due_at"]),
            reminder_id=sample["id"],
        )
    response = client.get(reminders["list_path"], headers=headers)
    captured.update(_capture_home_strong_auth(client, services, vectors))
    normalized = _Normalizer().value(captured)
    # The scheduled date is a fixed fixture value and is tested verbatim.
    normalized["reminders"] = {"http_status": response.status_code, "body": response.get_json()}
    history = http["audit_history"]
    sample = history["list_response"]["entries"][0]
    with patch("rex.mobile_api.routes.audit_history.uuid4", return_value=UUID(hex=sample["id"])):
        record_home_outcome(
            owner, sample["outcome"], sample["risk"], datetime.fromisoformat(sample["timestamp"])
        )
    outcome_page = client.get(history["list_path"], headers=headers)
    normalized["audit_history"] = {
        "http_status": outcome_page.status_code,
        "body": outcome_page.get_json(),
    }
    tasks = http["scheduled_tasks"]
    sample = tasks["list_response"]["tasks"][0]
    scheduled_at = datetime.fromisoformat(sample["scheduled_at"])
    services.scheduler_jobs_path = services.db_path.parent / "capture-jobs.json"
    Scheduler(
        services.scheduler_jobs_path, now_func=lambda: scheduled_at - timedelta(hours=1)
    ).add_job(
        job_id="task_fixture",
        name=sample["name"],
        metadata={"owner_user_id": owner, "data_scope": "private"},
    )
    task_page = client.get(tasks["list_path"], headers=headers)
    normalized["scheduled_tasks"] = {
        "http_status": task_page.status_code,
        "body": task_page.get_json(),
    }
    settings_root = services.db_path.parent / "capture-settings"
    source_policy = ContextSourcePolicyStore(settings_root / "sources")
    settings = ContextPrivacyService(
        source_policy_store=source_policy,
        location_grant_store=LocationGrantStore(
            settings_root / "location", source_policy_store=source_policy
        ),
        knowledge_base=KnowledgeBase(settings_root / "docs.json", settings_root / "index.json"),
        preference_store=ContextPrivacyPreferenceStore(settings_root / "preferences"),
    )
    settings.set_location_assist(owner_user_id=owner, enabled=True, actor_user_id=owner)
    settings.set_proactive_assistance(owner_user_id=owner, enabled=False, actor_user_id=owner)
    with patch(
        "rex.mobile_api.routes.settings._build_context_privacy_service", return_value=settings
    ):
        summary = client.get(http["settings_summary"]["path"], headers=headers)
    normalized["settings_summary"] = {
        "http_status": summary.status_code,
        "body": summary.get_json(),
    }
    normalized.update(capture_workflow_reviews(client, services, http, owner, headers))
    return normalized


def capture_workflow_reviews(
    client: Any, services: Any, http: dict, owner: str, headers: dict[str, str]
) -> dict[str, Any]:
    """Capture the draft and pending review projections for one paired owner."""
    from rex.contracts import ToolCall
    from rex.runtime.turn import AuthorizationSnapshotRef, TurnContext, TurnScope, TurnSource
    from rex.runtime.turn_engine import TurnEngine
    from rex.workflow import Workflow, WorkflowStep

    normalized: dict[str, Any] = {}
    workflows = http["workflow_drafts"]
    sample = workflows["list_response"]["workflows"][0]
    context = TurnContext.create(
        source=TurnSource.ELECTRON,
        scope=TurnScope.USER,
        user_id=owner,
        device_id=None,
        response_mode="screen",
        authorization=AuthorizationSnapshotRef("policy", "permissions"),
    )
    waiting = http["waiting_tasks"]
    approvals = http["approval_reviews"]
    review_sample = waiting["list_response"]["tasks"][0]
    step = WorkflowStep(
        description=review_sample["step"], tool_call=ToolCall(tool="status", args={})
    )
    plan = Workflow(title=sample["title"], steps=[step])
    with (
        patch.dict(
            "os.environ", {"ASKREX_USERS_DATA_DIR": str(services.db_path.parent / "drafts")}
        ),
        patch("rex.workflow.generate_workflow_id", return_value=sample["id"]),
    ):
        draft = TurnEngine().execute(context, lambda _: plan.save_owned_draft(context))
        review = TurnEngine().execute(
            context,
            lambda _: Workflow.request_owned_step_review(draft.workflow_id, step.step_id, context),
        )
        draft_page = client.get(workflows["list_path"], headers=headers)
        waiting_page = client.get(waiting["list_path"], headers=headers)
        approval_page = client.get(approvals["list_path"], headers=headers)
    normalized["workflow_drafts"] = {
        "http_status": draft_page.status_code,
        "body": draft_page.get_json(),
    }
    waiting_body = waiting_page.get_json()
    (row,) = waiting_body["tasks"]
    assert row["id"] == review.approval_id
    assert row["waiting_since"] == review.requested_at.isoformat().replace("+00:00", "Z")
    row.update(id=review_sample["id"], waiting_since=review_sample["waiting_since"])
    normalized["waiting_tasks"] = {"http_status": waiting_page.status_code, "body": waiting_body}
    approval_body = approval_page.get_json()
    (row,) = approval_body["approvals"]
    assert row["id"] == review.approval_id
    assert row["waiting_since"] == review.requested_at.isoformat().replace("+00:00", "Z")
    row.update(id=review_sample["id"], waiting_since=review_sample["waiting_since"])
    normalized["approval_reviews"] = {
        "http_status": approval_page.status_code,
        "body": approval_body,
    }
    return normalized


def _capture_home_strong_auth(client: Any, services: Any, vectors: dict) -> dict[str, Any]:
    """REV-09: the real strong-auth and Home command responses the phone parses.

    Home Assistant itself is replaced by fixed canonical outcomes; the gateway,
    strong-auth authority, approval consumption and envelopes are real.
    """
    from unittest.mock import patch

    from cryptography.hazmat.primitives.asymmetric import ec

    from rex.mobile_api.device_proof import sign_transcript
    from rex.mobile_api.strong_auth import StrongAuthChallenge, canonical_strong_auth_transcript
    from tests.mobile_api.conftest import (
        auth_header,
        create_user,
        enroll_presence,
        paired_login_tokens,
    )

    strong = vectors["http"]["strong_auth"]
    action = dict(strong["action"])
    authority = services.strong_auth_authority
    authority._nonce_generator = lambda: bytes(range(32))  # deterministic capture only
    create_user("cole", "pw-654321", admin=True)
    tokens = paired_login_tokens(client, "cole", "pw-654321", scopes=["home.control"])
    headers = auth_header(tokens["access_token"])
    captured: dict[str, Any] = {}
    unenrolled = client.post(
        strong["challenge_path"],
        json={"action_name": strong["action_name"], "action": action},
        headers=headers,
    )
    captured["strong_auth_presence_enrollment_required"] = {
        "http_status": unenrolled.status_code,
        "body": unenrolled.get_json(),
    }
    # A fixed synthetic presence key keeps the captured key thumbprint stable.
    enroll_presence(
        client, tokens, presence_private_key=ec.derive_private_key(0x5EED, ec.SECP256R1())
    )
    session = client.get("/mobile/auth/session", headers=headers)
    captured["session_with_presence"] = {
        "http_status": session.status_code,
        "body": session.get_json(),
    }

    def approve(record: bool = False) -> str:
        created = client.post(
            strong["challenge_path"],
            json={"action_name": strong["action_name"], "action": action},
            headers=headers,
        )
        body = created.get_json()
        if record:
            captured["strong_auth_challenge"] = {
                "http_status": created.status_code,
                "body": body,
            }
        challenge = StrongAuthChallenge(
            challenge_id=body["challenge_id"],
            action_name=body["action_name"],
            action_hash=body["action_hash"],
            risk_level=body["risk_level"],
            required_scope=body["required_scope"],
            nonce_b64=body["nonce"],
            desktop_id=body["desktop_id"],
            session_id=body["session_id"],
            user_id=body["user_id"],
            device_id=body["device_id"],
            grant_id=body["grant_id"],
            grant_version=body["grant_version"],
            expires_at=body["expires_at"],
            presence_key_id=body["presence_key_id"],
            presence_enrollment_version=body["presence_enrollment_version"],
            presence_policy_version=body["presence_policy_version"],
        )
        verified = client.post(
            strong["verify_path"],
            json={
                "challenge_id": challenge.challenge_id,
                "signature": sign_transcript(
                    tokens["_presence_key"], canonical_strong_auth_transcript(challenge)
                ),
            },
            headers=headers,
        )
        if record:
            captured["strong_auth_verify"] = {
                "http_status": verified.status_code,
                "body": verified.get_json(),
            }
        return str(verified.get_json()["approval_id"])

    def command(approval_id: str, outcome: dict[str, Any], payload: dict | None = None) -> Any:
        body = payload or {**action, "strong_auth_approval_id": approval_id}
        with patch("rex.mobile_api.routes.home.ha_call_service", return_value=outcome):
            response = client.post(strong["home_command_path"], json=body, headers=headers)
        return {"http_status": response.status_code, "body": response.get_json()}

    entity = action["entity_id"]
    approval = approve(record=True)
    captured["home_command_verified"] = command(
        approval, {"status": "verified", "success": True, "entity_id": entity}
    )
    captured["home_command_replayed"] = command(
        approval, {"status": "verified", "success": True, "entity_id": entity}
    )
    captured["home_command_attempted_unverified"] = command(
        approve(),
        {
            "status": "attempted_unverified",
            "success": False,
            "entity_id": entity,
            "detail": "Home Assistant accepted the command but the state could not be read back.",
        },
    )
    captured["home_command_denied"] = command(
        approve(),
        {"status": "denied", "success": False, "entity_id": entity, "detail": "Denied by policy."},
    )
    captured["home_command_failed"] = command(
        approve(),
        {
            "status": "failed",
            "success": False,
            "entity_id": entity,
            "detail": "Home Assistant is unavailable.",
        },
    )
    unconsumed = approve()
    captured["home_command_action_changed"] = command(
        unconsumed,
        {},
        payload={**action, "service": "turn_on", "strong_auth_approval_id": unconsumed},
    )
    captured["home_command_legacy_shape_rejected"] = command(
        unconsumed,
        {},
        payload={
            "device_id": entity,
            "target_state": "off",
            "command": f"set {entity} off",
            "client_context": {"device": "iphone"},
        },
    )
    return captured
