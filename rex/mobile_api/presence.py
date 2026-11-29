"""Presence-key enrollment for key-bound mobile strong authentication.

A paired phone holds two P-256 keys with different roles:

* ``pairing``: the existing device key. It proves device possession for
  pairing and session activation and may sign without a local prompt.
* ``presence``: a separate Secure Enclave key whose private-key use requires
  Face ID, Touch ID or the device passcode. Strong-auth v2 verifies only this
  key, so a pairing-key signature can never approve a high-risk action.

Enrollment binds the presence key to the approved device record:

1. ``create_challenge`` issues a short-lived, single-use enrollment challenge
   bound to the authenticated paired session, user, device, grant and desktop.
2. ``submit`` verifies two signatures over the same domain-separated
   transcript, one by the registered pairing key and one by the submitted
   presence key, rejects role confusion and key reuse, consumes the challenge
   once and records a ``pending`` enrollment.
3. The desktop owner approves or denies it on the local trusted surface. Approval
   rechecks the device and grant, rotates any previously active key and
   activates the new one with the next enrollment version.

Assurance boundary: enrollment proves possession of both keys. It cannot
remotely attest that the presence key lives in the Secure Enclave or that its
access control requires user presence; that holds for the genuine app, whose
native code creates the key with that access control. Client-reported fields
such as ``hardwareBacked`` are never treated as proof.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from rex.mobile_api.authorization import GrantAuthorizationError, load_active_grant
from rex.mobile_api.db import connect
from rex.mobile_api.device_proof import (
    ProofError,
    canonical_public_key_spki_b64,
    load_p256_public_key,
    public_key_thumbprint,
    verify_proof,
)

logger = logging.getLogger(__name__)

PRESENCE_POLICY_VERSION = "askrex-presence-v1"
PRESENCE_ROLE = "presence"
ENROLLMENT_DOMAIN = b"AskRex-Presence-Enroll-v1"
ENROLLMENT_TRANSCRIPT_TYPE = "askrex-presence-enrollment"
ENROLLMENT_TRANSCRIPT_VERSION = 1
ENROLLMENT_CHALLENGE_TTL_SECONDS = 120


class PresenceError(PermissionError):
    """Stable, secret-free presence-enrollment denial with a reason code."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


class PrincipalBinding(Protocol):
    user_id: str
    session_id: str
    paired_device_id: str | None
    grant_id: str | None
    desktop_id: str | None
    grant_version: int | None
    scopes: frozenset[str]


@dataclass(frozen=True)
class EnrollmentChallenge:
    challenge_id: str
    nonce_b64: str
    desktop_id: str
    session_id: str
    user_id: str
    device_id: str
    grant_id: str
    grant_version: int
    policy_version: str
    expires_at: str

    def public_payload(self) -> dict[str, Any]:
        return {
            "challenge_id": self.challenge_id,
            "nonce": self.nonce_b64,
            "desktop_id": self.desktop_id,
            "session_id": self.session_id,
            "user_id": self.user_id,
            "device_id": self.device_id,
            "grant_id": self.grant_id,
            "grant_version": self.grant_version,
            "policy_version": self.policy_version,
            "expires_at": self.expires_at,
            "transcript_type": ENROLLMENT_TRANSCRIPT_TYPE,
            "transcript_version": ENROLLMENT_TRANSCRIPT_VERSION,
        }


@dataclass(frozen=True)
class ActivePresenceKey:
    enrollment_id: str
    key_id: str
    public_key_b64: str
    enrollment_version: int
    policy_version: str


def canonical_enrollment_transcript(
    challenge: EnrollmentChallenge,
    *,
    presence_public_key_b64: str,
    presence_key_id: str,
    pairing_key_id: str,
) -> bytes:
    """Exact bytes both device keys sign for presence enrollment."""
    payload = {
        "typ": ENROLLMENT_TRANSCRIPT_TYPE,
        "v": ENROLLMENT_TRANSCRIPT_VERSION,
        "challenge_id": challenge.challenge_id,
        "nonce": challenge.nonce_b64,
        "desktop_id": challenge.desktop_id,
        "session_id": challenge.session_id,
        "user_id": challenge.user_id,
        "device_id": challenge.device_id,
        "grant_id": challenge.grant_id,
        "grant_version": challenge.grant_version,
        "policy_version": challenge.policy_version,
        "expires_at": challenge.expires_at,
        "role": PRESENCE_ROLE,
        "presence_public_key": presence_public_key_b64,
        "presence_key_id": presence_key_id,
        "pairing_key_id": pairing_key_id,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return ENROLLMENT_DOMAIN + b"\n" + body.encode("utf-8")


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def load_active_presence_key(conn: Any, device_id: str) -> ActivePresenceKey | None:
    """The device's active presence key, or ``None``. Revoked devices have none."""
    row = conn.execute(
        """
        SELECT k.enrollment_id, k.key_id, k.public_key_b64, k.enrollment_version,
               k.policy_version
        FROM mobile_presence_keys k
        JOIN mobile_paired_devices d ON d.device_id = k.device_id
        WHERE k.device_id = ? AND k.status = 'active' AND d.revoked_at IS NULL
        """,
        (device_id,),
    ).fetchone()
    if row is None or row["enrollment_version"] is None:
        return None
    return ActivePresenceKey(
        enrollment_id=str(row["enrollment_id"]),
        key_id=str(row["key_id"]),
        public_key_b64=str(row["public_key_b64"]),
        enrollment_version=int(row["enrollment_version"]),
        policy_version=str(row["policy_version"]),
    )


class PresenceKeyAuthority:
    """Issue, verify, approve and project presence-key enrollments."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], datetime] | None = None,
        id_generator: Callable[[], str] | None = None,
        nonce_generator: Callable[[], bytes] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.now = clock or (lambda: datetime.now(UTC))
        self._id_generator = id_generator or (lambda: str(uuid.uuid4()))
        self._nonce_generator = nonce_generator or (lambda: secrets.token_bytes(32))

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _require_paired(principal: PrincipalBinding) -> tuple[str, str, str, int]:
        if (
            principal.paired_device_id is None
            or principal.grant_id is None
            or principal.desktop_id is None
            or principal.grant_version is None
        ):
            raise PresenceError("paired_session_required", "A paired device session is required.")
        return (
            principal.paired_device_id,
            principal.grant_id,
            principal.desktop_id,
            principal.grant_version,
        )

    @staticmethod
    def _active_device(conn: Any, *, device_id: str, user_id: str, desktop_id: str) -> Any:
        row = conn.execute(
            """
            SELECT public_key_b64, key_thumbprint, revoked_at
            FROM mobile_paired_devices
            WHERE device_id = ? AND user_id = ? AND desktop_id = ?
            """,
            (device_id, user_id, desktop_id),
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            raise PresenceError("binding_revoked", "The paired device is no longer valid.")
        return row

    @staticmethod
    def _active_grant(
        conn: Any,
        *,
        grant_id: str,
        device_id: str,
        user_id: str,
        desktop_id: str,
        grant_version: int,
        now: datetime,
    ) -> None:
        try:
            load_active_grant(
                conn,
                device_id=device_id,
                grant_id=grant_id,
                expected_user_id=user_id,
                expected_desktop_id=desktop_id,
                expected_version=grant_version,
                now=now,
            )
        except GrantAuthorizationError as exc:
            raise PresenceError(
                "binding_revoked", "The paired device grant is no longer valid."
            ) from exc

    def _audit(self, conn: Any, event_type: str, **detail: Any) -> None:
        conn.execute(
            """
            INSERT INTO mobile_pairing_audit (
                event_id, event_type, request_id, device_id, grant_id, desktop_id,
                user_id, created_at, detail
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                event_type,
                detail.get("enrollment_id"),
                detail.get("device_id"),
                detail.get("grant_id"),
                detail.get("desktop_id"),
                detail.get("user_id"),
                self.now().isoformat(),
                detail.get("reason"),
            ),
        )

    # -- enrollment -------------------------------------------------------

    def create_challenge(self, principal: PrincipalBinding) -> EnrollmentChallenge:
        device_id, grant_id, desktop_id, grant_version = self._require_paired(principal)
        now = self.now()
        challenge = EnrollmentChallenge(
            challenge_id=self._id_generator(),
            nonce_b64=base64.b64encode(self._nonce_generator()).decode("ascii"),
            desktop_id=desktop_id,
            session_id=principal.session_id,
            user_id=principal.user_id,
            device_id=device_id,
            grant_id=grant_id,
            grant_version=grant_version,
            policy_version=PRESENCE_POLICY_VERSION,
            expires_at=(now + timedelta(seconds=ENROLLMENT_CHALLENGE_TTL_SECONDS)).isoformat(),
        )
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._active_device(
                conn, device_id=device_id, user_id=principal.user_id, desktop_id=desktop_id
            )
            self._active_grant(
                conn,
                grant_id=grant_id,
                device_id=device_id,
                user_id=principal.user_id,
                desktop_id=desktop_id,
                grant_version=grant_version,
                now=now,
            )
            conn.execute(
                """
                INSERT INTO mobile_presence_enrollment_challenges (
                    challenge_id, session_id, user_id, device_id, grant_id, grant_version,
                    desktop_id, nonce_b64, policy_version, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    challenge.challenge_id,
                    challenge.session_id,
                    challenge.user_id,
                    challenge.device_id,
                    challenge.grant_id,
                    challenge.grant_version,
                    challenge.desktop_id,
                    challenge.nonce_b64,
                    challenge.policy_version,
                    now.isoformat(),
                    challenge.expires_at,
                ),
            )
            conn.execute("COMMIT")
            return challenge
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def submit(
        self,
        principal: PrincipalBinding,
        *,
        challenge_id: str,
        presence_public_key_b64: str,
        pairing_signature_b64: str,
        presence_signature_b64: str,
    ) -> dict[str, str]:
        device_id, grant_id, desktop_id, grant_version = self._require_paired(principal)
        try:
            presence_key = load_p256_public_key(presence_public_key_b64)
        except ProofError as exc:
            raise PresenceError("invalid_key", "The presence public key is invalid.") from exc
        canonical_presence = canonical_public_key_spki_b64(presence_key)
        presence_key_id = public_key_thumbprint(canonical_presence)
        now = self.now()
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM mobile_presence_enrollment_challenges WHERE challenge_id = ?",
                (challenge_id,),
            ).fetchone()
            if row is None:
                raise PresenceError("invalid_challenge", "The enrollment challenge is invalid.")
            expected = (
                principal.session_id,
                principal.user_id,
                device_id,
                grant_id,
                grant_version,
                desktop_id,
            )
            actual = (
                str(row["session_id"]),
                str(row["user_id"]),
                str(row["device_id"]),
                str(row["grant_id"]),
                int(row["grant_version"]),
                str(row["desktop_id"]),
            )
            if actual != expected:
                raise PresenceError(
                    "binding_mismatch", "The enrollment challenge belongs to another session."
                )
            if row["used_at"] is not None:
                raise PresenceError("challenge_replayed", "The enrollment challenge was used.")
            if now >= _parse_time(str(row["expires_at"])):
                raise PresenceError("challenge_expired", "The enrollment challenge expired.")
            device = self._active_device(
                conn, device_id=device_id, user_id=principal.user_id, desktop_id=desktop_id
            )
            self._active_grant(
                conn,
                grant_id=grant_id,
                device_id=device_id,
                user_id=principal.user_id,
                desktop_id=desktop_id,
                grant_version=grant_version,
                now=now,
            )
            pairing_key_id = str(device["key_thumbprint"])
            if presence_key_id == pairing_key_id:
                raise PresenceError(
                    "role_confusion", "The presence key must differ from the pairing key."
                )
            if conn.execute(
                "SELECT 1 FROM mobile_paired_devices WHERE key_thumbprint = ?", (presence_key_id,)
            ).fetchone():
                raise PresenceError("key_reused", "This presence key is already registered.")
            challenge = EnrollmentChallenge(
                challenge_id=str(row["challenge_id"]),
                nonce_b64=str(row["nonce_b64"]),
                desktop_id=desktop_id,
                session_id=principal.session_id,
                user_id=principal.user_id,
                device_id=device_id,
                grant_id=grant_id,
                grant_version=grant_version,
                policy_version=str(row["policy_version"]),
                expires_at=str(row["expires_at"]),
            )
            transcript = canonical_enrollment_transcript(
                challenge,
                presence_public_key_b64=canonical_presence,
                presence_key_id=presence_key_id,
                pairing_key_id=pairing_key_id,
            )
            try:
                verify_proof(
                    public_key_b64=str(device["public_key_b64"]),
                    signature_b64=pairing_signature_b64,
                    transcript=transcript,
                )
                verify_proof(
                    public_key_b64=canonical_presence,
                    signature_b64=presence_signature_b64,
                    transcript=transcript,
                )
            except ProofError as exc:
                raise PresenceError(
                    "invalid_signature", "The enrollment proof is invalid."
                ) from exc
            existing = conn.execute(
                "SELECT enrollment_id, device_id, user_id, desktop_id, grant_id, grant_version, status "
                "FROM mobile_presence_keys WHERE key_id = ?",
                (presence_key_id,),
            ).fetchone()
            if existing is not None:
                same_device = (
                    existing["device_id"] == device_id
                    and existing["user_id"] == principal.user_id
                    and existing["desktop_id"] == desktop_id
                )
                if same_device and existing["status"] in {
                    "denied",
                    "superseded",
                    "revoked",
                    "rotated",
                }:
                    raise PresenceError("key_retired", "This approval key must be replaced.")
                if not (
                    same_device
                    and existing["status"] == "pending"
                    and existing["grant_id"] == grant_id
                    and existing["grant_version"] == grant_version
                ):
                    raise PresenceError("key_reused", "This presence key is already registered.")
            updated = conn.execute(
                "UPDATE mobile_presence_enrollment_challenges SET used_at = ? "
                "WHERE challenge_id = ? AND used_at IS NULL",
                (now.isoformat(), challenge_id),
            ).rowcount
            if updated != 1:
                raise PresenceError("challenge_replayed", "The enrollment challenge was used.")
            if existing is not None:
                conn.execute("COMMIT")
                return {
                    "enrollment_id": str(existing["enrollment_id"]),
                    "status": "pending",
                    "presence_key_id": presence_key_id,
                }
            conn.execute(
                "UPDATE mobile_presence_keys SET status = 'superseded', decided_at = ?, "
                "reason = 'superseded_by_new_request' WHERE device_id = ? AND status = 'pending'",
                (now.isoformat(), device_id),
            )
            enrollment_id = self._id_generator()
            conn.execute(
                """
                INSERT INTO mobile_presence_keys (
                    enrollment_id, key_id, device_id, user_id, desktop_id, grant_id,
                    grant_version, public_key_b64, role, policy_version, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    enrollment_id,
                    presence_key_id,
                    device_id,
                    principal.user_id,
                    desktop_id,
                    grant_id,
                    grant_version,
                    canonical_presence,
                    PRESENCE_ROLE,
                    challenge.policy_version,
                    now.isoformat(),
                ),
            )
            self._audit(
                conn,
                "presence_enrollment_requested",
                enrollment_id=enrollment_id,
                device_id=device_id,
                grant_id=grant_id,
                desktop_id=desktop_id,
                user_id=principal.user_id,
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        logger.info("Presence key enrollment requested (pending desktop approval)")
        return {
            "enrollment_id": enrollment_id,
            "status": "pending",
            "presence_key_id": presence_key_id,
        }

    # -- desktop owner decisions -----------------------------------------

    def list_pending(self, user_id: str) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT k.enrollment_id, k.key_id, k.device_id, k.created_at,
                       d.device_name, d.platform
                FROM mobile_presence_keys k
                JOIN mobile_paired_devices d ON d.device_id = k.device_id
                WHERE k.user_id = ? AND k.status = 'pending' AND d.revoked_at IS NULL
                ORDER BY k.created_at
                """,
                (user_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "enrollment_id": str(r["enrollment_id"]),
                "presence_key_id": str(r["key_id"]),
                "device_id": str(r["device_id"]),
                "device_name": str(r["device_name"]),
                "platform": str(r["platform"]),
                "requested_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def approve(self, enrollment_id: str, *, user_id: str, approved_by: str) -> dict[str, Any]:
        now = self.now()
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM mobile_presence_keys WHERE enrollment_id = ? AND user_id = ?",
                (enrollment_id, user_id),
            ).fetchone()
            if row is None or row["status"] != "pending":
                raise PresenceError("invalid_enrollment", "The enrollment is not pending.")
            device_id = str(row["device_id"])
            self._active_device(
                conn, device_id=device_id, user_id=user_id, desktop_id=str(row["desktop_id"])
            )
            self._active_grant(
                conn,
                grant_id=str(row["grant_id"]),
                device_id=device_id,
                user_id=user_id,
                desktop_id=str(row["desktop_id"]),
                grant_version=int(row["grant_version"]),
                now=now,
            )
            previous = conn.execute(
                "SELECT MAX(enrollment_version) AS v FROM mobile_presence_keys WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            version = int(previous["v"] or 0) + 1
            conn.execute(
                "UPDATE mobile_presence_keys SET status = 'rotated', decided_at = ?, "
                "reason = 'rotated_by_new_enrollment' WHERE device_id = ? AND status = 'active'",
                (now.isoformat(), device_id),
            )
            conn.execute(
                "UPDATE mobile_presence_keys SET status = 'active', enrollment_version = ?, "
                "decided_at = ?, decided_by = ? WHERE enrollment_id = ? AND status = 'pending'",
                (version, now.isoformat(), approved_by, enrollment_id),
            )
            self._audit(
                conn,
                "presence_enrollment_approved",
                enrollment_id=enrollment_id,
                device_id=device_id,
                grant_id=str(row["grant_id"]),
                desktop_id=str(row["desktop_id"]),
                user_id=user_id,
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return {
            "enrollment_id": enrollment_id,
            "presence_key_id": str(row["key_id"]),
            "enrollment_version": version,
            "status": "active",
        }

    def deny(self, enrollment_id: str, *, user_id: str, denied_by: str, reason: str) -> None:
        now = self.now()
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE mobile_presence_keys SET status = 'denied', decided_at = ?, "
                "decided_by = ?, reason = ? WHERE enrollment_id = ? AND user_id = ? "
                "AND status = 'pending'",
                (now.isoformat(), denied_by, reason[:120], enrollment_id, user_id),
            ).rowcount
            if updated != 1:
                raise PresenceError("invalid_enrollment", "The enrollment is not pending.")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def status_for_device(self, device_id: str | None) -> dict[str, Any]:
        """Session projection: enrollment state without key material."""
        if not device_id:
            return {
                "status": "none",
                "key_id": None,
                "enrollment_version": None,
                "policy_version": PRESENCE_POLICY_VERSION,
            }
        conn = connect(self.db_path)
        try:
            active = load_active_presence_key(conn, device_id)
            pending = conn.execute(
                "SELECT key_id FROM mobile_presence_keys WHERE device_id = ? AND status = 'pending'",
                (device_id,),
            ).fetchone()
        finally:
            conn.close()
        if active is not None:
            projection = {
                "status": "active",
                "key_id": active.key_id,
                "enrollment_version": active.enrollment_version,
                "policy_version": active.policy_version,
            }
            if pending is not None:
                projection["pending_key_id"] = str(pending["key_id"])
            return projection
        if pending is not None:
            return {
                "status": "pending",
                "key_id": str(pending["key_id"]),
                "enrollment_version": None,
                "policy_version": PRESENCE_POLICY_VERSION,
            }
        return {
            "status": "none",
            "key_id": None,
            "enrollment_version": None,
            "policy_version": PRESENCE_POLICY_VERSION,
        }


__all__ = [
    "ENROLLMENT_DOMAIN",
    "ENROLLMENT_TRANSCRIPT_TYPE",
    "ENROLLMENT_TRANSCRIPT_VERSION",
    "PRESENCE_POLICY_VERSION",
    "PRESENCE_ROLE",
    "ActivePresenceKey",
    "EnrollmentChallenge",
    "PresenceError",
    "PresenceKeyAuthority",
    "canonical_enrollment_transcript",
    "load_active_presence_key",
]
