"""Permissions system for Rex.

Provides a per-user permission model backed by data/users.db.

Permissions
-----------
- ``computer_control`` — read/write/execute files and apps on the desktop
- ``email_send``       — send email via configured email backend
- ``sms_send``         — send SMS via configured messaging backend
- ``ha_control``       — control Home Assistant entities
- ``openclaw_execute`` — execute approved OpenClaw capabilities
- ``admin``            — manage users and permissions

The first registered user is automatically granted ``admin``.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from enum import StrEnum
from pathlib import Path

from rex.identity import validate_user_id
from rex.runtime_paths import household_data_path

logger = logging.getLogger(__name__)


class Permission(StrEnum):
    """Enumeration of all supported permissions."""

    computer_control = "computer_control"
    email_send = "email_send"
    sms_send = "sms_send"
    ha_control = "ha_control"
    openclaw_execute = "openclaw_execute"
    admin = "admin"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _get_db_path() -> Path:
    """Return the canonical household users database path."""
    return household_data_path("users.db")


def _open_db() -> sqlite3.Connection:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    _init_schema(conn)
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    """Create the user_permissions table if it does not already exist."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_permissions (
            user_id    TEXT NOT NULL,
            permission TEXT NOT NULL,
            PRIMARY KEY (user_id, permission)
        )
    """)
    conn.commit()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def grant_permission(user_id: str, permission: Permission | str) -> None:
    """Grant *permission* to *user_id*.

    Silently succeeds if the permission is already granted.

    Args:
        user_id:    UUID of the target user.
        permission: A :class:`Permission` value or its string name.

    Raises:
        ValueError: If *permission* is not a recognised :class:`Permission`.
    """
    perm = Permission(permission) if isinstance(permission, str) else permission
    with _open_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO user_permissions (user_id, permission) VALUES (?, ?)",
            (user_id, perm.value),
        )
        conn.commit()
    logger.info("Granted %s to user %s", perm.value, user_id)


def revoke_permission(user_id: str, permission: Permission | str) -> None:
    """Revoke *permission* from *user_id*.

    Silently succeeds if the permission was not held.

    Args:
        user_id:    UUID of the target user.
        permission: A :class:`Permission` value or its string name.

    Raises:
        ValueError: If *permission* is not a recognised :class:`Permission`.
    """
    perm = Permission(permission) if isinstance(permission, str) else permission
    with _open_db() as conn:
        conn.execute(
            "DELETE FROM user_permissions WHERE user_id = ? AND permission = ?",
            (user_id, perm.value),
        )
        conn.commit()
    logger.info("Revoked %s from user %s", perm.value, user_id)


def check_permission(user_id: str, permission: Permission | str) -> bool:
    """Return ``True`` if *user_id* holds *permission*, ``False`` otherwise.

    Args:
        user_id:    UUID of the user to check.
        permission: A :class:`Permission` value or its string name.

    Raises:
        ValueError: If *permission* is not a recognised :class:`Permission`.
    """
    perm = Permission(permission) if isinstance(permission, str) else permission
    with _open_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM user_permissions WHERE user_id = ? AND permission = ?",
            (user_id, perm.value),
        ).fetchone()
    return row is not None


def get_permissions(user_id: str) -> list[str]:
    """Return a list of permission names held by *user_id*.

    Args:
        user_id: UUID of the user.

    Returns:
        List of permission value strings (e.g. ``["admin", "email_send"]``).
    """
    with _open_db() as conn:
        rows = conn.execute(
            "SELECT permission FROM user_permissions WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    return [r["permission"] for r in rows]


def list_home_permission_owners() -> tuple[str, ...]:
    """Find candidate owners for a resident Home poll without opening private profiles."""
    with closing(_open_db()) as conn:
        rows = conn.execute(
            "SELECT DISTINCT user_id FROM user_permissions WHERE permission IN (?, ?) ORDER BY user_id",
            (Permission.ha_control, Permission.admin),
        ).fetchall()
    owners: list[str] = []
    for row in rows:
        try:
            owners.append(validate_user_id(row["user_id"]))
        except (ValueError, TypeError):
            continue
    return tuple(owners)


def read_agent_workspace_grants(owner_user_id: str) -> frozenset[str]:
    """Read current workspace admission grants for an already validated principal."""
    from rex.agents.definition import validate_workspace_scope

    owner = validate_user_id(owner_user_id)
    path = _get_db_path().absolute()
    try:
        path.stat()
    except FileNotFoundError:
        return frozenset()

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        has_grants = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_workspace_grants'"
        ).fetchone()
        if not has_grants:
            return frozenset()
        rows = conn.execute(
            "SELECT workspace_scope FROM agent_workspace_grants WHERE owner_user_id = ?",
            (owner,),
        )
        return frozenset(validate_workspace_scope(row[0]) for row in rows)


def read_agent_workspace_grant_revision(owner_user_id: str, workspace_scope: str) -> str | None:
    """Read the revision of one current grant for a validated principal."""
    from rex.agents.definition import validate_workspace_scope

    owner = validate_user_id(owner_user_id)
    workspace = validate_workspace_scope(workspace_scope)
    path = _get_db_path().absolute()
    try:
        path.stat()
    except FileNotFoundError:
        return None

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn, conn:
        conn.execute("BEGIN")
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('agent_workspace_grants', 'agent_workspace_grant_revisions')"
            )
        }
        if "agent_workspace_grants" not in tables:
            return None
        if "agent_workspace_grant_revisions" in tables:
            rows = conn.execute(
                """
                SELECT grants.workspace_scope, revisions.revision
                FROM agent_workspace_grants AS grants
                LEFT JOIN agent_workspace_grant_revisions AS revisions
                    USING (owner_user_id, workspace_scope)
                WHERE grants.owner_user_id = ?
                """,
                (owner,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT workspace_scope, NULL FROM agent_workspace_grants WHERE owner_user_id = ?",
                (owner,),
            ).fetchall()
        grants = {validate_workspace_scope(scope): revision for scope, revision in rows}
        if workspace not in grants:
            return None
        revision = grants[workspace]
        if revision is None:
            # Pre-migration grants remain valid until explicitly revoked.
            return "legacy"
        return revision if isinstance(revision, str) and len(revision) == 32 else None


def _init_agent_workspace_grants(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_workspace_grants (
            owner_user_id TEXT NOT NULL,
            workspace_scope TEXT NOT NULL,
            PRIMARY KEY (owner_user_id, workspace_scope)
        )
    """)
    # Keep the original grant row shape for older writers. Triggers maintain
    # revision metadata in the same transaction as the grant.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_workspace_grant_revisions (
            owner_user_id TEXT NOT NULL,
            workspace_scope TEXT NOT NULL,
            revision TEXT NOT NULL,
            PRIMARY KEY (owner_user_id, workspace_scope)
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS set_agent_workspace_grant_revision
        AFTER INSERT ON agent_workspace_grants
        BEGIN
            INSERT INTO agent_workspace_grant_revisions (owner_user_id, workspace_scope, revision)
            VALUES (NEW.owner_user_id, NEW.workspace_scope, lower(hex(randomblob(16))))
            ON CONFLICT(owner_user_id, workspace_scope) DO UPDATE SET revision = excluded.revision;
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS remove_agent_workspace_grant_revision
        AFTER DELETE ON agent_workspace_grants
        BEGIN
            DELETE FROM agent_workspace_grant_revisions
            WHERE owner_user_id = OLD.owner_user_id AND workspace_scope = OLD.workspace_scope;
        END
    """)


def create_first_agent_workspace_grant(
    owner_user_id: str,
    workspace_scope: str,
    *,
    actor_user_id: str,
    visit_open: Callable[[], bool],
) -> bool:
    """Create the first grant atomically after a trusted owner confirmation."""
    from rex.agents.definition import validate_workspace_scope

    owner = validate_user_id(owner_user_id)
    if owner != validate_user_id(actor_user_id):
        raise PermissionError("workspace grants require the owner")
    workspace = validate_workspace_scope(workspace_scope)
    with closing(_open_db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _init_agent_workspace_grants(conn)
        if not visit_open():
            raise PermissionError("Workspace confirmation is no longer current")
        inserted = conn.execute(
            """
            INSERT INTO agent_workspace_grants (owner_user_id, workspace_scope)
            SELECT ?, ? WHERE NOT EXISTS (
                SELECT 1 FROM agent_workspace_grants WHERE owner_user_id = ? OR workspace_scope = ?
            )
            """,
            (owner, workspace, owner, workspace),
        ).rowcount
        if not visit_open():
            raise PermissionError("Workspace confirmation is no longer current")
        return inserted == 1


def set_agent_workspace_grant(
    owner_user_id: str,
    workspace_scope: str,
    *,
    actor_user_id: str,
    allowed: bool,
    visit_open: Callable[[], bool] | None = None,
) -> None:
    """Persist a grant or revocation from a trusted owner management boundary."""
    from rex.agents.definition import validate_workspace_scope

    owner = validate_user_id(owner_user_id)
    if owner != validate_user_id(actor_user_id):
        raise PermissionError("workspace grants require the owner")
    workspace = validate_workspace_scope(workspace_scope)
    if type(allowed) is not bool:
        raise ValueError("workspace grant decision must be a boolean")

    with closing(_open_db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _init_agent_workspace_grants(conn)
        if visit_open is not None and not visit_open():
            raise PermissionError("Workspace confirmation is no longer current")
        if allowed:
            conn.execute(
                "INSERT OR IGNORE INTO agent_workspace_grants "
                "(owner_user_id, workspace_scope) VALUES (?, ?)",
                (owner, workspace),
            )
        else:
            conn.execute(
                "DELETE FROM agent_workspace_grants WHERE owner_user_id = ? AND workspace_scope = ?",
                (owner, workspace),
            )
        if visit_open is not None and not visit_open():
            raise PermissionError("Workspace confirmation is no longer current")


def bootstrap_admin_if_first_user(user_id: str) -> None:
    """Grant ``admin`` to *user_id* if no admins exist yet.

    Should be called immediately after a new user is registered so that the
    first account in a fresh deployment automatically becomes the administrator.

    Args:
        user_id: UUID of the newly registered user.
    """
    with _open_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM user_permissions WHERE permission = ?",
            (Permission.admin.value,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT OR IGNORE INTO user_permissions (user_id, permission) VALUES (?, ?)",
                (user_id, Permission.admin.value),
            )
            conn.commit()
            logger.info("Bootstrapped admin permission for first user %s", user_id)


__all__ = [
    "Permission",
    "bootstrap_admin_if_first_user",
    "check_permission",
    "get_permissions",
    "grant_permission",
    "read_agent_workspace_grant_revision",
    "read_agent_workspace_grants",
    "revoke_permission",
    "set_agent_workspace_grant",
]
