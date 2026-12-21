"""Core-to-iPhone device capability requests (master sections 19.4 and 21).

Rex Core queues a bounded request for one capability on one currently paired device.
The phone collects pending requests for its own grant, asks its owner through the
on-device capability broker, and submits exactly one result. Core reads that result
once. A queued request grants nothing: the phone still applies device support, iOS
permission, the owner's decision and its own per-skill grant.

Private result values are short-lived. They are never logged and are erased when
read, when the request expires, or after a short retention window.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
import unicodedata
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from rex.agents.invocation import AgentInvocation, current_agent_invocation
from rex.mobile_api.authorization import GrantAuthorizationError, load_active_grant, require_scope
from rex.mobile_api.db import connect
from rex.policy import PolicyDecision
from rex.runtime.cancellation import current_turn_cancellation
from rex.runtime.turn import IdentityResolution, ResponseMode, TurnScope, TurnSource

SCOPE = "device.capabilities"
_MOTION_CAPABILITIES = frozenset(
    {"sensor.accelerometer", "sensor.gyroscope", "sensor.magnetometer", "sensor.barometer"}
)

# Must match the iPhone catalog (AskRex-Mobile services/capabilities/types.ts).
CAPABILITY_IDS: tuple[str, ...] = (
    "sensor.accelerometer",
    "sensor.gyroscope",
    "sensor.magnetometer",
    "sensor.device_motion",
    "sensor.barometer",
    "sensor.pedometer",
    "sensor.activity",
    "sensor.heading",
    "location.current",
    "location.heading",
    "location.foreground_updates",
    "location.background_updates",
    "location.significant_changes",
    "location.visits",
    "location.geofence",
    "camera.photo",
    "camera.video",
    "camera.front",
    "camera.rear",
    "camera.torch",
    "camera.barcode",
    "camera.depth",
    "camera.lidar_scene_depth",
    "ar.world_tracking",
    "ar.scene_understanding",
    "audio.microphone",
    "audio.playback",
    "speech.recognition",
    "health.read",
    "health.write",
    "health.subscribe",
    "contacts.read",
    "contacts.write",
    "calendar.read",
    "calendar.write",
    "reminders.read",
    "reminders.write",
    "photos.select",
    "photos.library_read",
    "photos.library_write",
    "files.select",
    "bluetooth.scan",
    "bluetooth.connect",
    "nfc.scan",
    "nearby.uwb_range",
    "network.local",
    "network.state",
    "homekit.read",
    "homekit.control",
    "matter.commission",
    "notifications.receive",
    "notifications.send_local",
    "biometric.authenticate",
    "media.library",
    "media.playback",
    "media.apple_music",
    "device.proximity",
    "device.battery",
    "device.network",
    "device.orientation",
    "device.screen_brightness",
    "device.haptics",
    "clipboard.read",
    "clipboard.write",
    "share.present",
    "links.open",
)
_CAPABILITIES = frozenset(CAPABILITY_IDS)
# Background features are refused until a reviewed background implementation exists.
ACCESS_MODES = frozenset({"once", "foreground_session"})
RESULT_STATUSES = frozenset(
    {
        "ok",
        "unsupported",
        "entitlement_missing",
        "not_requested",
        "denied",
        "restricted",
        "unavailable",
        "cancelled",
        "expired",
        "error",
    }
)
MAX_DURATION_SECONDS = 60
MAX_PURPOSE_LENGTH = 200
MAX_PARAMETER_KEYS = 16
MAX_PARAMETER_BYTES = 2_048
MAX_RESULT_BYTES = 16_384
MAX_PENDING_PER_DEVICE = 8
DEFAULT_TTL_SECONDS = 120
MAX_TTL_SECONDS = 600
RESULT_RETENTION = timedelta(minutes=10)
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REQUEST_ID = re.compile(r"^dcr_[A-Za-z0-9_-]{22,64}$")


class DeviceCapabilityError(ValueError):
    """Invalid request, or a request that is not available to this caller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DeviceBinding:
    """The exact paired device a request is addressed to."""

    user_id: str
    device_id: str
    grant_id: str
    desktop_id: str


@dataclass(frozen=True)
class DeviceCapabilityResult:
    request_id: str
    capability_id: str
    status: str
    value: Any


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _now(now: datetime | None) -> datetime:
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return moment.astimezone(UTC)


def _bounded_json(value: Any, limit: int) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (RecursionError, TypeError, ValueError) as exc:
        raise DeviceCapabilityError("invalid_value", "Value must be plain JSON.") from exc
    if len(encoded) > limit:
        raise DeviceCapabilityError("too_large", "Value is too large.")
    return encoded


def _purpose(raw: object) -> str:
    if not isinstance(raw, str):
        raise DeviceCapabilityError("invalid_purpose", "A purpose is required.")
    purpose = raw.strip()
    if (
        not purpose
        or len(purpose) > MAX_PURPOSE_LENGTH
        or any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in purpose)
    ):
        raise DeviceCapabilityError("invalid_purpose", "The purpose is invalid.")
    return purpose


def _parameters(raw: object) -> str:
    if raw is None:
        return "{}"
    if type(raw) is not dict or len(raw) > MAX_PARAMETER_KEYS:
        raise DeviceCapabilityError("invalid_parameters", "Parameters must be a small object.")
    if not all(isinstance(key, str) for key in raw):
        raise DeviceCapabilityError("invalid_parameters", "Parameter names must be text.")
    return _bounded_json(raw, MAX_PARAMETER_BYTES)


def _valid_motion_parameters(parameters: dict[str, Any]) -> bool:
    count = parameters.get("sample_count", 1)
    interval = parameters.get("interval_ms", 100)
    return (
        not set(parameters) - {"sample_count", "interval_ms"}
        and type(count) is int
        and 1 <= count <= 20
        and type(interval) is int
        and 50 <= interval <= 1_000
    )


def _valid_motion_result(capability_id: str, parameters: dict[str, Any], value: Any) -> bool:
    if capability_id not in _MOTION_CAPABILITIES or not _valid_motion_parameters(parameters):
        return False
    if type(value) is not dict or set(value) != {"samples", "interval_ms"}:
        return False
    samples = value["samples"]
    interval = value["interval_ms"]
    if type(samples) is not list or len(samples) != parameters.get("sample_count", 1):
        return False
    if type(interval) is not int or interval != parameters.get("interval_ms", 100):
        return False
    axes = {"pressure"} if capability_id == "sensor.barometer" else {"x", "y", "z"}
    return all(
        type(sample) is dict
        and set(sample) == axes
        and all(
            type(axis) in {int, float} and abs(axis) <= 1e9 and math.isfinite(axis)
            for axis in sample.values()
        )
        for sample in samples
    )


def _purge(conn: sqlite3.Connection, now: datetime) -> None:
    """Expire overdue requests and erase old private values."""
    stamp = _iso(now)
    conn.execute(
        """UPDATE mobile_device_capability_requests
           SET state = 'expired', result_value = NULL
           WHERE state IN ('pending', 'completed') AND expires_at <= ?""",
        (stamp,),
    )
    conn.execute(
        """DELETE FROM mobile_device_capability_requests
           WHERE state != 'pending' AND COALESCE(completed_at, expires_at) <= ?""",
        (_iso(now - RESULT_RETENTION),),
    )


def _transaction(db_path: Path | str) -> sqlite3.Connection:
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
    except BaseException:
        conn.close()
        raise
    return conn


def _finish(conn: sqlite3.Connection, ok: bool) -> None:
    try:
        conn.execute("COMMIT" if ok else "ROLLBACK")
    finally:
        conn.close()


def _active_binding(conn: sqlite3.Connection, binding: DeviceBinding, now: datetime) -> None:
    try:
        grant = load_active_grant(
            conn,
            device_id=binding.device_id,
            grant_id=binding.grant_id,
            expected_user_id=binding.user_id,
            expected_desktop_id=binding.desktop_id,
            now=now,
        )
        require_scope(frozenset(grant.scopes), SCOPE)
    except GrantAuthorizationError as exc:
        raise DeviceCapabilityError("device_unavailable", "The device is not available.") from exc


def reviewed_motion_targets(
    db_path: Path, owner: str, *, limit: int
) -> list[tuple[DeviceBinding, str]]:
    """Snapshot eligible iPhones on this Core for a trusted desktop review."""
    if not db_path.is_file():
        raise DeviceCapabilityError("device_unavailable", "No eligible phone is available.")
    targets: list[tuple[DeviceBinding, str]] = []
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            """SELECT d.device_id, d.device_name, d.desktop_id, g.grant_id
               FROM mobile_paired_devices d
               JOIN mobile_pairing_authority a ON a.singleton = 1 AND a.desktop_id = d.desktop_id
               JOIN mobile_device_grants g ON g.device_id = d.device_id
               WHERE d.user_id = ? AND d.platform = 'ios' AND d.revoked_at IS NULL
                 AND g.version = (SELECT MAX(version) FROM mobile_device_grants
                                  WHERE device_id = d.device_id)
               ORDER BY d.created_at, d.device_id""",
            (owner,),
        )
        for row in rows:
            binding = DeviceBinding(owner, row["device_id"], row["grant_id"], row["desktop_id"])
            try:
                _active_binding(conn, binding, _now(None))
            except DeviceCapabilityError:
                continue
            if len(targets) == limit:
                raise DeviceCapabilityError(
                    "device_unavailable", "Too many eligible phones for one review."
                )
            name = row["device_name"]
            name = name.strip() if isinstance(name, str) else ""
            label = name if name.isprintable() and 0 < len(name) <= 128 else "Paired iPhone"
            targets.append((binding, label))
    if not targets:
        raise DeviceCapabilityError("device_unavailable", "No eligible phone is available.")
    if len(targets) == 1:
        return targets
    return [
        (binding, f"{label} (pairing {hashlib.sha256(binding.device_id.encode()).hexdigest()[:8]})")
        for binding, label in targets
    ]


def has_current_motion_grant(db_path: Path, binding: DeviceBinding) -> bool:
    with closing(connect(db_path)) as conn:
        authority = conn.execute(
            "SELECT desktop_id FROM mobile_pairing_authority WHERE singleton = 1"
        ).fetchone()
        if authority is None or authority["desktop_id"] != binding.desktop_id:
            return False
        try:
            _active_binding(conn, binding, _now(None))
        except DeviceCapabilityError:
            return False
    return True


def _authorized_agent(binding: DeviceBinding) -> AgentInvocation:
    invocation = current_agent_invocation()
    if (
        invocation is not None
        and invocation.has_authenticated_desktop_visit
        and invocation.run.parent_run_id is None
        and invocation.run.owner_user_id == binding.user_id == invocation.turn.user_id
        and invocation.turn.scope is TurnScope.USER
        and invocation.turn.identity_resolution is IdentityResolution.EXPLICIT
        and invocation.turn.source is TurnSource.ELECTRON
        and invocation.turn.response_mode is ResponseMode.SCREEN
        and current_turn_cancellation() is invocation.turn.cancellation
    ):
        # This admits a consent request. Only the iPhone can authorize the actual reading.
        decision = invocation.authorize_tool(
            SCOPE, PolicyDecision(allowed=True, reason="request_phone_consent"), True
        )
        if decision.allowed and not decision.denied and not decision.requires_approval:
            return invocation
    raise DeviceCapabilityError("not_found", "Request not found.")


def create_agent_request(
    db_path: Path | str,
    binding: DeviceBinding,
    *,
    capability_id: str,
    purpose: str,
    duration_seconds: int = 10,
    parameters: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> str:
    """Queue one bounded motion request for the current interactive desktop run."""
    invocation = _authorized_agent(binding)
    if capability_id not in _MOTION_CAPABILITIES:
        raise DeviceCapabilityError("unknown_capability", "Unknown capability.")
    return _create_request(
        db_path,
        binding,
        capability_id=capability_id,
        skill_id=invocation.run.agent_id,
        purpose=purpose,
        access_mode="once",
        duration_seconds=duration_seconds,
        parameters=parameters,
        ttl_seconds=DEFAULT_TTL_SECONDS,
        now=now,
        requester=invocation,
    )


def create_request(
    db_path: Path | str,
    binding: DeviceBinding,
    *,
    capability_id: str,
    skill_id: str,
    purpose: str,
    access_mode: str = "once",
    duration_seconds: int = 30,
    parameters: dict[str, Any] | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: datetime | None = None,
) -> str:
    """Queue one request for a currently paired device holding the device.capabilities scope."""
    if current_agent_invocation() is not None:
        raise DeviceCapabilityError("not_found", "Request not found.")
    return _create_request(
        db_path,
        binding,
        capability_id=capability_id,
        skill_id=skill_id,
        purpose=purpose,
        access_mode=access_mode,
        duration_seconds=duration_seconds,
        parameters=parameters,
        ttl_seconds=ttl_seconds,
        now=now,
        requester=None,
    )


def _create_request(
    db_path: Path | str,
    binding: DeviceBinding,
    *,
    capability_id: str,
    skill_id: str,
    purpose: str,
    access_mode: str,
    duration_seconds: int,
    parameters: dict[str, Any] | None,
    ttl_seconds: int,
    now: datetime | None,
    requester: AgentInvocation | None,
) -> str:
    if capability_id not in _CAPABILITIES:
        raise DeviceCapabilityError("unknown_capability", "Unknown capability.")
    if not isinstance(skill_id, str) or not _ID.fullmatch(skill_id):
        raise DeviceCapabilityError("invalid_request", "The requester is invalid.")
    if access_mode not in ACCESS_MODES:
        raise DeviceCapabilityError("unsupported_access_mode", "Unsupported access mode.")
    if (
        type(duration_seconds) is not int
        or not 1 <= duration_seconds <= MAX_DURATION_SECONDS
        or type(ttl_seconds) is not int
        or not 1 <= ttl_seconds <= MAX_TTL_SECONDS
    ):
        raise DeviceCapabilityError("invalid_duration", "Duration or lifetime is out of range.")
    clean_purpose = _purpose(purpose)
    encoded_parameters = _parameters(parameters)
    if capability_id in _MOTION_CAPABILITIES and not _valid_motion_parameters(
        json.loads(encoded_parameters)
    ):
        raise DeviceCapabilityError("invalid_parameters", "Motion parameters are invalid.")
    request_id = "dcr_" + secrets.token_urlsafe(24)
    conn = _transaction(db_path)
    ok = False
    try:
        if requester is not None:
            if _authorized_agent(binding) is not requester:
                raise DeviceCapabilityError("not_found", "Request not found.")
            ttl_seconds = min(ttl_seconds, int(requester.remaining_seconds()))
            run_id = requester.run.run_id
            if ttl_seconds < 1 or not requester.reserve_paired_device_request(
                Path(db_path),
                lambda: _retire_agent_requests(db_path, binding.user_id, run_id),
            ):
                raise DeviceCapabilityError("not_found", "Request not found.")
        moment = _now(now)
        _purge(conn, moment)
        _active_binding(conn, binding, moment)
        pending = conn.execute(
            """SELECT COUNT(*) FROM mobile_device_capability_requests
               WHERE user_id = ? AND device_id = ? AND state = 'pending'""",
            (binding.user_id, binding.device_id),
        ).fetchone()[0]
        if pending >= MAX_PENDING_PER_DEVICE:
            raise DeviceCapabilityError(
                "too_many_pending", "Too many pending requests for this device."
            )
        conn.execute(
            """INSERT INTO mobile_device_capability_requests (
                   request_id, user_id, device_id, grant_id, desktop_id, capability_id, skill_id,
                   purpose, access_mode, duration_seconds, parameters_json, created_at,
                   expires_at, state, requester_run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                request_id,
                binding.user_id,
                binding.device_id,
                binding.grant_id,
                binding.desktop_id,
                capability_id,
                skill_id,
                clean_purpose,
                access_mode,
                duration_seconds,
                encoded_parameters,
                _iso(moment),
                _iso(moment + timedelta(seconds=ttl_seconds)),
                requester.run.run_id if requester is not None else None,
            ),
        )
        # The visit or scope may retire while the pairing and queue are checked.
        # Roll back the staged request before it becomes visible to the phone.
        if requester is not None and _authorized_agent(binding) is not requester:
            raise DeviceCapabilityError("not_found", "Request not found.")
        ok = True
        return request_id
    finally:
        _finish(conn, ok)


def _retire_agent_requests(db_path: Path | str, user_id: str, run_id: str) -> None:
    conn = _transaction(db_path)
    ok = False
    try:
        conn.execute(
            """UPDATE mobile_device_capability_requests
               SET state = 'cancelled', result_status = NULL, result_value = NULL, completed_at = ?
               WHERE user_id = ? AND requester_run_id = ? AND state IN ('pending', 'completed')""",
            (_iso(_now(None)), user_id, run_id),
        )
        ok = True
    finally:
        _finish(conn, ok)


def pending_for_device(
    db_path: Path | str,
    binding: DeviceBinding,
    *,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
) -> list[dict[str, Any]]:
    """Pending, unexpired requests addressed to exactly this user, device and grant."""
    conn = _transaction(db_path)
    ok = False
    try:
        moment = _now(clock() if clock is not None else now)
        _active_binding(conn, binding, moment)
        _purge(conn, moment)
        rows = conn.execute(
            """SELECT request_id, capability_id, skill_id, purpose, access_mode,
                      duration_seconds, parameters_json, expires_at
               FROM mobile_device_capability_requests
               WHERE user_id = ? AND device_id = ? AND grant_id = ? AND desktop_id = ?
                 AND state = 'pending'
               ORDER BY created_at, request_id
               LIMIT ?""",
            (
                binding.user_id,
                binding.device_id,
                binding.grant_id,
                binding.desktop_id,
                MAX_PENDING_PER_DEVICE,
            ),
        ).fetchall()
        ok = True
        return [
            {
                "request_id": row["request_id"],
                "capability_id": row["capability_id"],
                "skill_id": row["skill_id"],
                "purpose": row["purpose"],
                "access_mode": row["access_mode"],
                "duration_seconds": row["duration_seconds"],
                "parameters": json.loads(row["parameters_json"]),
                "expires_at": row["expires_at"],
            }
            for row in rows
        ]
    finally:
        _finish(conn, ok)


def submit_result(
    db_path: Path | str,
    binding: DeviceBinding,
    request_id: str,
    *,
    status: object,
    value: Any = None,
    clock: Callable[[], datetime] | None = None,
    authorize: Callable[[sqlite3.Connection, datetime], None] | None = None,
) -> None:
    """Record the one result for a pending request addressed to this exact device grant."""
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise DeviceCapabilityError("not_found", "Request not found.")
    if not isinstance(status, str) or status not in RESULT_STATUSES:
        raise DeviceCapabilityError("invalid_status", "Unknown result status.")
    if status == "ok":
        if value is None:
            raise DeviceCapabilityError("invalid_value", "A successful result needs a value.")
        encoded = _bounded_json(value, MAX_RESULT_BYTES)
    elif value is not None:
        raise DeviceCapabilityError("invalid_value", "Only a successful result carries a value.")
    else:
        encoded = None
    conn = _transaction(db_path)
    ok = False
    try:
        moment = _now(clock() if clock is not None else None)
        _active_binding(conn, binding, moment)
        if authorize is not None:
            authorize(conn, moment)
        _purge(conn, moment)
        row = conn.execute(
            """SELECT state, capability_id, parameters_json FROM mobile_device_capability_requests
               WHERE request_id = ? AND user_id = ? AND device_id = ? AND grant_id = ?
                 AND desktop_id = ?""",
            (request_id, binding.user_id, binding.device_id, binding.grant_id, binding.desktop_id),
        ).fetchone()
        # Another owner's, expired, purged and unknown requests are indistinguishable.
        if row is None or row["state"] == "expired":
            raise DeviceCapabilityError("not_found", "Request not found.")
        if row["state"] != "pending":
            raise DeviceCapabilityError("conflict", "A result was already recorded.")
        if status == "ok" and not _valid_motion_result(
            row["capability_id"], json.loads(row["parameters_json"]), value
        ):
            raise DeviceCapabilityError(
                "invalid_value", "The value does not match the motion request."
            )
        conn.execute(
            """UPDATE mobile_device_capability_requests
               SET state = 'completed', result_status = ?, result_value = ?, completed_at = ?
               WHERE request_id = ? AND state = 'pending'""",
            (status, encoded, _iso(moment), request_id),
        )
        ok = True
    finally:
        _finish(conn, ok)


def take_result(
    db_path: Path | str, user_id: str, request_id: str, *, now: datetime | None = None
) -> DeviceCapabilityResult | None:
    """Core reads a completed result once; the private value is erased in the same transaction.

    Returns None while pending, an expiry or cancellation outcome without a value, or
    the completed device response. Other owners' and already-consumed requests are hidden.
    """
    if current_agent_invocation() is not None:
        raise DeviceCapabilityError("not_found", "Request not found.")
    return _take_result(db_path, user_id, request_id, now=now)


def take_agent_result(
    db_path: Path | str, binding: DeviceBinding, request_id: str, *, now: datetime | None = None
) -> DeviceCapabilityResult | None:
    """Only the original, still-authorized desktop run can consume this reading."""
    invocation = _authorized_agent(binding)
    result = _take_result(db_path, binding.user_id, request_id, now=now, binding=binding)
    # A terminal commit may wait for another reader. Recheck before disclosure.
    if _authorized_agent(binding) is not invocation:
        raise DeviceCapabilityError("not_found", "Request not found.")
    if result is not None and result.status == "ok":
        # The final agent policy lookup can outlast revocation of the exact phone grant.
        conn = connect(db_path)
        try:
            _active_binding(conn, binding, _now(now))
        except DeviceCapabilityError:
            return DeviceCapabilityResult(request_id, result.capability_id, "cancelled", None)
        finally:
            conn.close()
        invocation.turn.cancellation.raise_if_cancelled()
    return result


def _take_result(
    db_path: Path | str,
    user_id: str,
    request_id: str,
    *,
    now: datetime | None,
    binding: DeviceBinding | None = None,
) -> DeviceCapabilityResult | None:
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise DeviceCapabilityError("not_found", "Request not found.")
    conn = _transaction(db_path)
    ok = False
    try:
        requester_run_id = _authorized_agent(binding).run.run_id if binding else None
        # A request can expire while SQLite is waiting for its write lock.
        moment = _now(now)
        _purge(conn, moment)
        row = conn.execute(
            """SELECT capability_id, state, result_status, result_value, device_id, grant_id, desktop_id
               FROM mobile_device_capability_requests
               WHERE request_id = ? AND user_id = ? AND requester_run_id IS ?""",
            (request_id, user_id, requester_run_id),
        ).fetchone()
        if row is None or row["state"] not in {"pending", "completed", "expired", "cancelled"}:
            raise DeviceCapabilityError("not_found", "Request not found.")
        if binding and (binding.device_id, binding.grant_id, binding.desktop_id) != (
            row["device_id"],
            row["grant_id"],
            row["desktop_id"],
        ):
            raise DeviceCapabilityError("not_found", "Request not found.")
        if row["state"] in {"pending", "completed"}:
            try:
                _active_binding(
                    conn,
                    DeviceBinding(user_id, row["device_id"], row["grant_id"], row["desktop_id"]),
                    moment,
                )
            except DeviceCapabilityError:
                conn.execute(
                    """UPDATE mobile_device_capability_requests
                       SET state = 'consumed', result_value = NULL, completed_at = ? WHERE request_id = ?""",
                    (_iso(moment), request_id),
                )
                ok = True
                return DeviceCapabilityResult(request_id, row["capability_id"], "cancelled", None)
        if row["state"] == "pending":
            ok = True
            return None
        conn.execute(
            """UPDATE mobile_device_capability_requests
               SET state = 'consumed', result_value = NULL,
                   completed_at = COALESCE(completed_at, ?)
               WHERE request_id = ?""",
            (_iso(moment), request_id),
        )
        ok = True
        if row["state"] != "completed":
            # No device result arrived: report the truthful terminal state without a value.
            return DeviceCapabilityResult(request_id, row["capability_id"], row["state"], None)
        value = json.loads(row["result_value"]) if row["result_value"] is not None else None
        return DeviceCapabilityResult(request_id, row["capability_id"], row["result_status"], value)
    finally:
        _finish(conn, ok)


def cancel_for_device(
    db_path: Path | str, user_id: str, device_id: str, *, now: datetime | None = None
) -> int:
    """Cancel every pending request for a device, for example on revocation."""
    moment = _now(now)
    conn = _transaction(db_path)
    ok = False
    try:
        _purge(conn, moment)
        cursor = conn.execute(
            """UPDATE mobile_device_capability_requests
               SET state = 'cancelled', completed_at = ?
               WHERE user_id = ? AND device_id = ? AND state = 'pending'""",
            (_iso(moment), user_id, device_id),
        )
        ok = True
        return cursor.rowcount
    finally:
        _finish(conn, ok)


__all__ = [
    "ACCESS_MODES",
    "CAPABILITY_IDS",
    "DeviceBinding",
    "DeviceCapabilityError",
    "DeviceCapabilityResult",
    "RESULT_STATUSES",
    "SCOPE",
    "cancel_for_device",
    "create_agent_request",
    "create_request",
    "pending_for_device",
    "submit_result",
    "take_agent_result",
    "take_result",
]
