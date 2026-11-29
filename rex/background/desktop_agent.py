"""Shared framing and proofs for the resident desktop agent channel."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import secrets
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

from rex.agents.definition import validate_workspace_scope
from rex.credential_vault import CredentialVaultBackend, get_credential_vault
from rex.identity import get_desktop_owner_snapshot, validate_user_id

DESKTOP_AGENT_TYPE = "desktop_agent"
DESKTOP_LIGHT_SCHEDULE_TYPE = "desktop_light_schedule"
DESKTOP_AGENT_MODEL_TYPE = "desktop_agent_model"
DESKTOP_AGENT_MODEL_STATES = {"cold", "busy", "ready", "route_unavailable", "draft_conflict"}
DESKTOP_AGENT_ACTIVATE_TYPE = "desktop_agent_activate"
DESKTOP_AGENT_ACTIVATE_STATES = {"activated", "activation_blocked", "draft_conflict"}
DESKTOP_SUGGESTION_REVIEW_TYPE = "desktop_suggestion_review"
MAX_DESKTOP_REVIEW_ITEMS = 5
MAX_DESKTOP_REVIEW_ITEM_CHARS = 512
DESKTOP_PROOF_TIMEOUT = 5.0
DESKTOP_AGENT_TIMEOUT = 180.0
DESKTOP_LIGHT_CONFIRM_TIMEOUT = 60.0
DESKTOP_FRAME_LIMIT = 32 * 1024
MAX_DESKTOP_TEXT_CHARS = 4096
_PROOF_PATTERN = re.compile(r"[0-9a-f]{64}")
_KEY_REF = "cred_AskRexDesktopAgentRuntimeKey_v01"


def is_proof(value: object) -> bool:
    return isinstance(value, str) and _PROOF_PATTERN.fullmatch(value) is not None


def desktop_proof(key: bytes, role: str, *fields: object) -> str:
    """Domain-separate this protocol from all other uses of the endpoint."""
    message = json.dumps(
        ["askrex-desktop-agent-v1", role, *fields], ensure_ascii=True, separators=(",", ":")
    ).encode("ascii")
    return hmac.digest(key, message, "sha256").hex()


def parse_desktop_request(
    value: object, *, channel: str = DESKTOP_AGENT_TYPE
) -> tuple[str, str, str, str, str]:
    if (
        not isinstance(value, list)
        or len(value) != 5
        or any(not isinstance(field, str) for field in value)
    ):
        raise ValueError("Invalid desktop agent request")
    owner, generation, agent, workspace, transcript = value
    if not 0 < len(generation) <= 128 or not generation.isascii():
        raise ValueError("Invalid desktop owner generation")
    if channel == DESKTOP_SUGGESTION_REVIEW_TYPE:
        if (agent, workspace, transcript) != ("", "", ""):
            raise ValueError("Invalid desktop suggestion review")
        return validate_user_id(owner), generation, agent, workspace, transcript
    if channel == DESKTOP_LIGHT_SCHEDULE_TYPE:
        if (
            not re.fullmatch(r"apr_[0-9a-f]{32}", agent)
            or not is_proof(workspace)
            or transcript != "hourly"
        ):
            raise ValueError("Invalid desktop light schedule")
        return validate_user_id(owner), generation, agent, workspace, transcript
    if channel in {DESKTOP_AGENT_MODEL_TYPE, DESKTOP_AGENT_ACTIVATE_TYPE} and not is_proof(
        transcript
    ):
        raise ValueError("Invalid agent draft revision")
    if not 0 < len(transcript) <= MAX_DESKTOP_TEXT_CHARS or not transcript.strip():
        raise ValueError("Invalid desktop agent text")
    transcript.encode("utf-8", errors="strict")
    return (
        validate_user_id(owner),
        generation,
        validate_workspace_scope(agent),
        validate_workspace_scope(workspace),
        transcript,
    )


def _desktop_vault(state_dir: Path) -> CredentialVaultBackend:
    return get_credential_vault(vault_path_override=state_dir / "desktop-agent-vault.json")


def provision_desktop_listener_key(state_dir: Path) -> bytes:
    """Replace the protected, copy-local key for each new Core listener."""
    value = secrets.token_hex(32)
    _desktop_vault(state_dir).set_secret(
        _KEY_REF, value, integration="desktop-agent", account=None, slot="runtime-listener"
    )
    return bytes.fromhex(value)


async def invoke_resident_desktop_agent(
    state_dir: Path, *, owner: str, agent: str, workspace: str, transcript: str
) -> str:
    """Connect only after verifying Core's proof. The owning task holds the socket."""
    return await _invoke_desktop_channel(
        state_dir, owner=owner, fields=(agent, workspace, transcript)
    )


async def schedule_resident_light(
    state_dir: Path,
    *,
    owner: str,
    approval: str,
    digest: str,
    confirm: Callable[[str], Awaitable[bool]],
) -> str:
    return await _invoke_desktop_channel(
        state_dir,
        owner=owner,
        fields=(approval, digest, "hourly"),
        channel=DESKTOP_LIGHT_SCHEDULE_TYPE,
        confirm=confirm,
    )


async def inspect_resident_agent_model(
    state_dir: Path, *, owner: str, agent: str, workspace: str, revision: str
) -> str:
    """Return a point-in-time, content-free model observation from resident Core."""
    result = await _invoke_desktop_channel(
        state_dir,
        owner=owner,
        fields=(agent, workspace, revision),
        channel=DESKTOP_AGENT_MODEL_TYPE,
    )
    if result not in DESKTOP_AGENT_MODEL_STATES:
        raise ValueError("Invalid resident model observation")
    return result


async def activate_resident_agent_draft(
    state_dir: Path, *, owner: str, agent: str, workspace: str, confirmed_revision: str
) -> str:
    """Submit an exact revision to Core after trusted desktop confirmation."""
    result = await _invoke_desktop_channel(
        state_dir,
        owner=owner,
        fields=(agent, workspace, confirmed_revision),
        channel=DESKTOP_AGENT_ACTIVATE_TYPE,
    )
    if result not in DESKTOP_AGENT_ACTIVATE_STATES:
        raise ValueError("Invalid resident activation result")
    return result


async def review_resident_suggestions(state_dir: Path, *, owner: str) -> list[str]:
    """Read passive advice through the protected desktop visit."""
    result = await _invoke_desktop_channel(
        state_dir, owner=owner, fields=("", "", ""), channel=DESKTOP_SUGGESTION_REVIEW_TYPE
    )
    items = json.loads(result)
    if (
        not isinstance(items, list)
        or len(items) > MAX_DESKTOP_REVIEW_ITEMS
        or any(
            not isinstance(item, str) or not 0 < len(item) <= MAX_DESKTOP_REVIEW_ITEM_CHARS
            for item in items
        )
    ):
        raise ValueError("Invalid resident suggestion review")
    return [str(item) for item in items]


async def _invoke_desktop_channel(
    state_dir: Path,
    *,
    owner: str,
    fields: tuple[str, str, str],
    channel: str = DESKTOP_AGENT_TYPE,
    confirm: Callable[[str], Awaitable[bool]] | None = None,
) -> str:
    from rex.background.core_server import CoreEndpoint

    selected = get_desktop_owner_snapshot()
    if selected is None or selected[0] != owner:
        raise PermissionError("Desktop owner is unavailable")
    request = parse_desktop_request([owner, selected[1], *fields], channel=channel)
    channel_fields = () if channel == DESKTOP_AGENT_TYPE else (channel,)
    value = _desktop_vault(state_dir).get_secret(
        _KEY_REF, integration="desktop-agent", account=None, slot="runtime-listener"
    )
    if not isinstance(value, str) or not is_proof(value):
        raise PermissionError("Desktop channel is unavailable")
    key = bytes.fromhex(value)
    with (state_dir / "core-endpoint.json").open("rb") as handle:
        endpoint = CoreEndpoint.from_dict(json.loads(handle.read(2048)))

    async with asyncio.timeout(DESKTOP_PROOF_TIMEOUT):
        reader, writer = await asyncio.open_connection(
            endpoint.host, endpoint.port, limit=DESKTOP_FRAME_LIMIT
        )
    try:
        async with asyncio.timeout(DESKTOP_PROOF_TIMEOUT):
            client_nonce = secrets.token_hex(32)
            await _write_frame(writer, {"type": channel, "nonce": client_nonce})
            hello = await _read_frame(reader)
            core_nonce, proof = hello.get("nonce"), hello.get("proof")
            if (
                hello.get("ok") is not True
                or not is_proof(core_nonce)
                or not isinstance(proof, str)
                or not is_proof(proof)
                or not hmac.compare_digest(
                    proof, desktop_proof(key, "core", *channel_fields, client_nonce, core_nonce)
                )
                or get_desktop_owner_snapshot() != selected
            ):
                raise PermissionError("Desktop channel authority changed")
            await _write_frame(
                writer,
                {
                    "request": request,
                    "proof": desktop_proof(
                        key, "desktop", *channel_fields, client_nonce, core_nonce, request
                    ),
                },
            )
        if confirm is not None:
            async with asyncio.timeout(DESKTOP_LIGHT_CONFIRM_TIMEOUT + DESKTOP_PROOF_TIMEOUT):
                frame = await _read_frame(reader)
                preview, proof = frame.get("preview"), frame.get("proof")
                if (
                    set(frame) != {"preview", "proof"}
                    or not isinstance(preview, str)
                    or len(preview) > 2048
                    or not isinstance(proof, str)
                    or not hmac.compare_digest(
                        proof, desktop_proof(key, "preview", client_nonce, core_nonce, preview)
                    )
                    or get_desktop_owner_snapshot() != selected
                ):
                    raise PermissionError("Desktop light schedule preview unavailable")
                if not await confirm(preview):
                    return "cancelled"
                if get_desktop_owner_snapshot() != selected:
                    raise PermissionError("Desktop channel authority changed")
                await _write_frame(
                    writer,
                    {"proof": desktop_proof(key, "confirm", client_nonce, core_nonce, preview)},
                )
        timeout = DESKTOP_AGENT_TIMEOUT if channel == DESKTOP_AGENT_TYPE else DESKTOP_PROOF_TIMEOUT
        async with asyncio.timeout(timeout + DESKTOP_PROOF_TIMEOUT):
            result = await _read_frame(reader)
        reply, proof = result.get("reply"), result.get("proof")
        request_bound_role = {
            DESKTOP_AGENT_MODEL_TYPE: "model_result",
            DESKTOP_AGENT_ACTIVATE_TYPE: "activation_result",
            DESKTOP_SUGGESTION_REVIEW_TYPE: "suggestion_review_result",
        }.get(channel)
        if (
            result.get("ok") is not True
            or not isinstance(reply, str)
            or len(reply) > MAX_DESKTOP_TEXT_CHARS
            or not isinstance(proof, str)
            or not is_proof(proof)
            or not hmac.compare_digest(
                proof,
                (
                    desktop_proof(key, request_bound_role, client_nonce, core_nonce, request, reply)
                    if request_bound_role is not None
                    else desktop_proof(key, "result", client_nonce, core_nonce, reply)
                ),
            )
            or get_desktop_owner_snapshot() != selected
        ):
            raise PermissionError("Desktop agent result unavailable")
        return reply
    except (asyncio.IncompleteReadError, ConnectionError):
        raise PermissionError("Desktop channel closed before a confirmed result") from None
    finally:
        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()


async def _write_frame(writer: asyncio.StreamWriter, payload: dict[str, object]) -> None:
    writer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
    await writer.drain()


async def _read_frame(reader: asyncio.StreamReader) -> dict[str, object]:
    raw = await reader.readuntil(b"\n")
    response = json.loads(raw)
    if not isinstance(response, dict):
        raise ValueError("Invalid desktop channel response")
    return response
