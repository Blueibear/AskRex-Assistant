"""Durable provenance for agent invocations entering the canonical TurnEngine."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from rex.actions.lifecycle import ActionLifecycleSnapshot, ActionState
from rex.background.lock import AlreadyRunningError, SingleInstanceLock
from rex.file_transactions import is_redirected_path
from rex.identity import validate_user_id
from rex.runtime.events import EventKind, TurnEvent
from rex.runtime.turn import IdentityResolution, ResponseMode, TurnContext, TurnScope, TurnSource
from rex.runtime_paths import users_data_dir

from .definition import AgentDefinition, _require_identifier
from .lifecycle import AgentLifecycle
from .policy import MAX_AGENT_TOOL_CALLS

if TYPE_CHECKING:
    from rex.email_service import EmailInboxPosition


CALENDAR_AGENT_SOURCE = "calendar_agent"
INBOX_AGENT_SOURCE = "email_inbox_agent"
HOME_LIGHT_AGENT_SOURCE = "home_assistant_light_agent"
HOME_LIGHT_OCCURRENCE_MAX_AGE = timedelta(seconds=150)
REPOSITORY_AGENT_SOURCE = "github_repository_agent"
TIMER_AGENT_SOURCE = "timer_agent"
FILE_AGENT_SOURCE = "private_file_agent"
WEBHOOK_AGENT_SOURCE = "private_webhook_agent"
_OPAQUE_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


class AgentRunStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    #: The process holding the run ended before a terminal event was stored.
    #: The outcome is unknown: linked actions may have been attempted, so the
    #: run is never treated as failed-and-safe-to-retry or as completed.
    INTERRUPTED = "interrupted"


_HOLDER_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_TERMINAL_STATUS = {
    EventKind.COMPLETED: AgentRunStatus.COMPLETED,
    EventKind.FAILED: AgentRunStatus.FAILED,
    EventKind.CANCELLED: AgentRunStatus.CANCELLED,
}
_RECORDED_ACTION_STATES = frozenset(
    {
        ActionState.COMPLETED,
        ActionState.VERIFIED,
        ActionState.UNVERIFIED,
        ActionState.FAILED,
        ActionState.CANCELLED,
    }
)


def require_agent_turn_owner(context: TurnContext) -> str:
    """Require trusted personal provenance before resolving agent-owned data."""
    if context.scope is not TurnScope.USER or context.identity_resolution not in {
        IdentityResolution.EXPLICIT,
        IdentityResolution.VOICE_RECOGNIZED,
    }:
        raise PermissionError("active agent and trusted owner workspace required")
    return validate_user_id(context.user_id)


@dataclass(frozen=True, slots=True)
class AgentRun:
    run_id: str
    root_run_id: str
    parent_run_id: str | None
    owner_user_id: str
    workspace_scope: str
    agent_id: str
    agent_version: int
    turn_id: str
    source: TurnSource
    status: AgentRunStatus
    duration_ms: int | None

    def audit_projection(self) -> dict[str, str | int | None]:
        """Return generated correlation IDs and outcome metadata only."""
        return {
            "run_id": self.run_id,
            "root_run_id": self.root_run_id,
            "parent_run_id": self.parent_run_id,
            "turn_id": self.turn_id,
            "agent_version": self.agent_version,
            "source": self.source.value,
            "status": self.status.value,
            "duration_ms": self.duration_ms,
        }


class AgentOccurrenceClaimed(RuntimeError):
    """A trusted trigger occurrence already has a durable run."""


@dataclass(frozen=True, slots=True)
class MonitorOccurrence:
    source: str
    trigger_id: str
    due_at: datetime

    def __post_init__(self) -> None:
        _require_identifier(self.source, "source")
        _require_identifier(self.trigger_id, "trigger_id")
        if self.source == INBOX_AGENT_SOURCE and not _OPAQUE_KEY_RE.fullmatch(self.trigger_id):
            raise ValueError("Inbox occurrences require an opaque message key")
        if self.source == HOME_LIGHT_AGENT_SOURCE and not _OPAQUE_KEY_RE.fullmatch(self.trigger_id):
            raise ValueError("Home Assistant occurrences require an opaque transition key")
        if self.source == REPOSITORY_AGENT_SOURCE and not _OPAQUE_KEY_RE.fullmatch(self.trigger_id):
            raise ValueError("Repository occurrences require an opaque transition key")
        if self.source == TIMER_AGENT_SOURCE and not _OPAQUE_KEY_RE.fullmatch(self.trigger_id):
            raise ValueError("Timer occurrences require an opaque timer key")
        if self.source == FILE_AGENT_SOURCE and not _OPAQUE_KEY_RE.fullmatch(self.trigger_id):
            raise ValueError("File occurrences require an opaque change key")
        if self.source == WEBHOOK_AGENT_SOURCE and not _OPAQUE_KEY_RE.fullmatch(self.trigger_id):
            raise ValueError("Webhook occurrences require an opaque event key")
        if not isinstance(self.due_at, datetime) or self.due_at.utcoffset() is None:
            raise ValueError("monitor occurrence requires a timezone-aware due time")
        object.__setattr__(self, "due_at", self.due_at.astimezone(UTC))


class AgentRunStore:
    """Transactional journal scoped to the trusted owner and workspace.

    Every store instance has a random holder identity and keeps an OS file lock
    for that identity while it may own running rows. Reconciliation marks a
    running row interrupted only when its holder lock can be acquired, which
    proves the holding process (or store) no longer exists. Wall-clock and
    monotonic times are never compared across processes.
    """

    def __init__(self, *, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else users_data_dir()
        self._holder_id = uuid4().hex
        self._holder_locks: dict[str, SingleInstanceLock] = {}
        self._holder_guard = threading.Lock()
        self._closed = False

    @property
    def holder_id(self) -> str:
        return self._holder_id

    def _journal_path(self, owner: str) -> Path:
        return self._root / owner / "agents" / "runs.sqlite3"

    def _check_storage(
        self,
        path: Path,
        *,
        sqlite_sidecars: bool = False,
        check_visit: Callable[[], None] | None = None,
    ) -> None:
        current = self._root
        entries = [current]
        for part in path.relative_to(self._root).parts:
            current /= part
            entries.append(current)
        if sqlite_sidecars:
            entries.extend(
                path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm")
            )
        for entry in entries:
            if check_visit is not None:
                check_visit()
            if is_redirected_path(entry):
                raise OSError("Agent run storage is redirected")

    def _holder_lock_path(self, owner: str, holder_id: str) -> Path:
        return self._root / owner / "agents" / "holders" / f"{holder_id}.lock"

    def _hold(self, owner: str) -> None:
        with self._holder_guard:
            if self._closed:
                raise RuntimeError("agent run store is closed to new runs")
            path = self._holder_lock_path(owner, self._holder_id)
            self._check_storage(path)
            if owner in self._holder_locks:
                return
            lock = SingleInstanceLock(path)
            lock.acquire()
            try:
                self._check_storage(path)
            except OSError:
                lock.close()
                raise
            self._holder_locks[owner] = lock

    def close(self) -> None:
        """Release holder locks after draining work and prevent new admission."""
        with self._holder_guard:
            self._closed = True
            locks, self._holder_locks = self._holder_locks, {}
        for lock in locks.values():
            lock.close()

    def _holder_is_gone(self, owner: str, holder_id: str | None) -> bool:
        if holder_id is None:
            # Rows written before holder tracking cannot be owned by a live store.
            return True
        if holder_id == self._holder_id:
            return False
        if not isinstance(holder_id, str) or not _HOLDER_ID_RE.fullmatch(holder_id):
            return False
        path = self._holder_lock_path(owner, holder_id)
        try:
            self._check_storage(path)
            if not path.is_file():
                # Missing or damaged lock evidence cannot show ownership has ended.
                return False
            with SingleInstanceLock(path):
                self._check_storage(path)
        except (AlreadyRunningError, OSError):
            return False
        return True

    @staticmethod
    def _has_holder_column(connection: sqlite3.Connection) -> bool:
        return any(
            row[1] == "holder_id" for row in connection.execute("PRAGMA table_info(agent_runs)")
        )

    @staticmethod
    def _action_columns(connection: sqlite3.Connection) -> set[str]:
        return {row[1] for row in connection.execute("PRAGMA table_info(agent_run_actions)")}

    @classmethod
    def _prepare_schema(cls, connection: sqlite3.Connection) -> None:
        objects = connection.execute("""SELECT count(*) FROM sqlite_master
               WHERE (type = 'table' AND name IN ('agent_runs', 'agent_run_actions',
                       'agent_monitor_occurrences', 'agent_inbox_position'))
                  OR (type = 'index' AND name IN ('agent_inbox_occurrence_key',
                      'agent_timer_occurrence_key', 'agent_file_occurrence_key',
                      'agent_webhook_occurrence_key'))""").fetchone()[0]
        if (
            objects == 8
            and cls._has_holder_column(connection)
            and "outcome" in cls._action_columns(connection)
        ):
            return
        # Legacy sqlite3 transaction handling autocommits DDL unless we begin
        # explicitly. Migrate atomically and serialize concurrent first opens.
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_runs (
                    run_id TEXT PRIMARY KEY,
                    root_run_id TEXT NOT NULL,
                    parent_run_id TEXT,
                    owner_user_id TEXT NOT NULL,
                    workspace_scope TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    agent_version INTEGER NOT NULL,
                    turn_id TEXT NOT NULL UNIQUE,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_ns INTEGER NOT NULL,
                    duration_ms INTEGER,
                    holder_id TEXT
                )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_run_actions (
                    run_id TEXT NOT NULL,
                    action_id TEXT NOT NULL,
                    outcome TEXT,
                    PRIMARY KEY (run_id, action_id)
                )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_monitor_occurrences (
                    owner_user_id TEXT NOT NULL,
                    workspace_scope TEXT NOT NULL,
                    source TEXT NOT NULL,
                    trigger_id TEXT NOT NULL,
                    due_at TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    PRIMARY KEY (owner_user_id, workspace_scope, source, trigger_id, due_at)
                )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_inbox_position (
                    owner_user_id TEXT PRIMARY KEY,
                    grant_id TEXT NOT NULL,
                    account_key TEXT NOT NULL,
                    generation_key TEXT NOT NULL,
                    next_uid INTEGER NOT NULL,
                    observed_from TEXT NOT NULL
                )""")
            connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_inbox_occurrence_key
                   ON agent_monitor_occurrences (owner_user_id, trigger_id)
                   WHERE source = 'email_inbox_agent'""")
            connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_timer_occurrence_key
                   ON agent_monitor_occurrences (owner_user_id, trigger_id)
                   WHERE source = 'timer_agent'""")
            connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_file_occurrence_key
                   ON agent_monitor_occurrences (owner_user_id, trigger_id)
                   WHERE source = 'private_file_agent'""")
            connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_webhook_occurrence_key
                   ON agent_monitor_occurrences (owner_user_id, trigger_id)
                   WHERE source = 'private_webhook_agent'""")
            if not cls._has_holder_column(connection):
                connection.execute("ALTER TABLE agent_runs ADD COLUMN holder_id TEXT")
            if "outcome" not in cls._action_columns(connection):
                connection.execute("ALTER TABLE agent_run_actions ADD COLUMN outcome TEXT")

    @contextmanager
    def _connect(
        self,
        owner: str,
        *,
        before_open: Callable[[], None] | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> Iterator[sqlite3.Connection]:
        path = self._journal_path(owner)
        self._check_storage(path, sqlite_sidecars=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._check_storage(path, sqlite_sidecars=True)
        if before_open is not None:
            before_open()
        with closing(sqlite3.connect(path)) as connection, connection:
            self._check_storage(path, sqlite_sidecars=True)
            connection.row_factory = sqlite3.Row
            self._prepare_schema(connection)
            yield connection
            self._check_storage(path, sqlite_sidecars=True)
            if before_commit is not None:
                before_commit()

    @staticmethod
    def _record(row: sqlite3.Row) -> AgentRun:
        return AgentRun(
            run_id=row["run_id"],
            root_run_id=row["root_run_id"],
            parent_run_id=row["parent_run_id"],
            owner_user_id=row["owner_user_id"],
            workspace_scope=row["workspace_scope"],
            agent_id=row["agent_id"],
            agent_version=row["agent_version"],
            turn_id=row["turn_id"],
            source=TurnSource(row["source"]),
            status=AgentRunStatus(row["status"]),
            duration_ms=row["duration_ms"],
        )

    @staticmethod
    def _get_row(
        connection: sqlite3.Connection, owner: str, workspace: str, run_id: str
    ) -> sqlite3.Row | None:
        row = connection.execute(
            "SELECT * FROM agent_runs WHERE owner_user_id = ? AND workspace_scope = ? AND run_id = ?",
            (owner, workspace, run_id),
        ).fetchone()
        return cast(sqlite3.Row | None, row)

    @staticmethod
    def _inbox_position(
        connection: sqlite3.Connection, owner: str, grant_id: str, account_key: str
    ) -> EmailInboxPosition | None:
        from rex.email_backends.imap_smtp import ImapInboxPosition
        from rex.email_service import EmailInboxPosition

        row = connection.execute(
            """SELECT generation_key, next_uid, observed_from FROM agent_inbox_position
               WHERE owner_user_id = ? AND grant_id = ? AND account_key = ?""",
            (owner, grant_id, account_key),
        ).fetchone()
        if row is None:
            return None
        generation, next_uid, observed_from = row
        observed = datetime.fromisoformat(observed_from)
        if (
            not _OPAQUE_KEY_RE.fullmatch(generation)
            or type(next_uid) is not int
            or not 1 <= next_uid <= 0xFFFFFFFF
            or observed.utcoffset() is None
        ):
            raise ValueError("invalid stored Inbox position")
        return EmailInboxPosition(account_key, ImapInboxPosition(generation, next_uid), observed)

    def read_inbox_position(
        self,
        *,
        actor_user_id: str,
        grant_id: str,
        account_key: str,
        require_current: Callable[[], None],
    ) -> EmailInboxPosition | None:
        owner = validate_user_id(actor_user_id)
        _require_identifier(grant_id, "grant_id")
        if not _OPAQUE_KEY_RE.fullmatch(account_key):
            raise ValueError("Inbox position requires an opaque account key")
        require_current()
        with self._connect(
            owner, before_open=require_current, before_commit=require_current
        ) as connection:
            require_current()
            return self._inbox_position(connection, owner, grant_id, account_key)

    def save_inbox_position(
        self,
        position: EmailInboxPosition,
        *,
        actor_user_id: str,
        grant_id: str,
        expected: EmailInboxPosition | None,
        require_current: Callable[[], None],
    ) -> bool:
        """Advance one consent's cursor only after the caller settles its observations."""
        owner = validate_user_id(actor_user_id)
        _require_identifier(grant_id, "grant_id")
        if (
            not _OPAQUE_KEY_RE.fullmatch(position.account_key)
            or not _OPAQUE_KEY_RE.fullmatch(position.mailbox.generation_key)
            or type(position.mailbox.next_uid) is not int
            or not 1 <= position.mailbox.next_uid <= 0xFFFFFFFF
            or position.observed_from.utcoffset() is None
        ):
            raise ValueError("invalid Inbox position")
        if expected is not None and (
            expected.account_key != position.account_key
            or position.observed_from < expected.observed_from
            or (
                expected.mailbox.generation_key == position.mailbox.generation_key
                and position.mailbox.next_uid < expected.mailbox.next_uid
            )
        ):
            raise ValueError("Inbox positions cannot move backwards within a mailbox generation")
        require_current()
        with self._connect(
            owner, before_open=require_current, before_commit=require_current
        ) as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_current()
            if self._inbox_position(connection, owner, grant_id, position.account_key) != expected:
                return False
            connection.execute(
                """INSERT INTO agent_inbox_position
                   (owner_user_id, grant_id, account_key, generation_key, next_uid, observed_from)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(owner_user_id) DO UPDATE SET
                   grant_id = excluded.grant_id, account_key = excluded.account_key,
                   generation_key = excluded.generation_key, next_uid = excluded.next_uid,
                   observed_from = excluded.observed_from""",
                (
                    owner,
                    grant_id,
                    position.account_key,
                    position.mailbox.generation_key,
                    position.mailbox.next_uid,
                    position.observed_from.astimezone(UTC).isoformat(),
                ),
            )
        return True

    def start(
        self,
        definition: AgentDefinition,
        context: TurnContext,
        *,
        workspace_scope: str,
        parent_run_id: str | None = None,
        monitor_occurrence: MonitorOccurrence | None = None,
        check_admission: Callable[[], None] | None = None,
        check_deadline: Callable[[], None] | None = None,
    ) -> AgentRun:
        """Journal a trusted user turn with an optional still-active parent."""
        owner = require_agent_turn_owner(context)
        workspace = _require_identifier(workspace_scope, "workspace_scope")
        turn_bytes = bytes.fromhex(context.turn_id)
        if len(turn_bytes) != 16 or turn_bytes.hex() != context.turn_id:
            raise ValueError("a generated turn ID is required")
        if (
            definition.owner_user_id != owner
            or definition.workspace_scope != workspace
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
        ):
            raise PermissionError("active agent and trusted owner workspace required")

        if monitor_occurrence is not None and (
            context.response_mode is not ResponseMode.AUTOMATION or parent_run_id is not None
        ):
            raise PermissionError("monitor occurrence requires a root unattended turn")
        if (
            monitor_occurrence is not None
            and monitor_occurrence.source == INBOX_AGENT_SOURCE
            and check_admission is None
        ):
            raise PermissionError("Inbox occurrence requires a current admission check")
        if (
            monitor_occurrence is not None
            and monitor_occurrence.source == HOME_LIGHT_AGENT_SOURCE
            and check_admission is None
        ):
            raise PermissionError("Home Assistant occurrence requires a current admission check")
        if (
            monitor_occurrence is not None
            and monitor_occurrence.source == REPOSITORY_AGENT_SOURCE
            and check_admission is None
        ):
            raise PermissionError("Repository occurrence requires a current admission check")
        if (
            monitor_occurrence is not None
            and monitor_occurrence.source == TIMER_AGENT_SOURCE
            and check_admission is None
        ):
            raise PermissionError("Timer occurrence requires a current admission check")
        if (
            monitor_occurrence is not None
            and monitor_occurrence.source == FILE_AGENT_SOURCE
            and check_admission is None
        ):
            raise PermissionError("File occurrence requires a current admission check")
        if (
            monitor_occurrence is not None
            and monitor_occurrence.source == WEBHOOK_AGENT_SOURCE
            and check_admission is None
        ):
            raise PermissionError("Webhook occurrence requires a current admission check")

        run_id = uuid4().hex
        root_run_id = run_id

        def require_live_turn() -> None:
            # SQLite work and the final path check can outlast admission.
            if check_deadline is not None:
                check_deadline()
            context.cancellation.raise_if_cancelled()

        def require_commit_authority() -> None:
            require_live_turn()
            if monitor_occurrence is not None and check_admission is not None:
                # The occurrence and run inserts are still provisional.
                check_admission()
                require_live_turn()

        # Hold the liveness lock before any running row names this holder.
        journal_path = self._journal_path(owner)
        self._check_storage(journal_path, sqlite_sidecars=True)
        self._hold(owner)
        with self._connect(owner, before_commit=require_commit_authority) as connection:
            # Serialize lineage checks and insert against a concurrent parent finish.
            connection.execute("BEGIN IMMEDIATE")
            if parent_run_id is not None:
                parent = self._get_row(connection, owner, workspace, parent_run_id)
                if (
                    parent is None
                    or parent["status"] != AgentRunStatus.RUNNING
                    or parent["source"] != context.source
                ):
                    raise PermissionError("active parent in the same invocation scope required")
                root_run_id = parent["root_run_id"]
            # The write lock may have blocked after TurnEngine admitted the turn.
            context.cancellation.raise_if_cancelled()
            if check_admission is not None:
                check_admission()
            self._check_storage(journal_path, sqlite_sidecars=True)
            if monitor_occurrence is not None:
                occurrence = connection.execute(
                    """INSERT INTO agent_monitor_occurrences
                       (owner_user_id, workspace_scope, source, trigger_id, due_at, run_id)
                       VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                    (
                        owner,
                        workspace,
                        monitor_occurrence.source,
                        monitor_occurrence.trigger_id,
                        monitor_occurrence.due_at.isoformat(),
                        run_id,
                    ),
                )
                if occurrence.rowcount != 1:
                    raise AgentOccurrenceClaimed("monitor occurrence already has a run")
            connection.execute(
                """INSERT INTO agent_runs
                   (run_id, root_run_id, parent_run_id, owner_user_id, workspace_scope, agent_id,
                    agent_version, turn_id, source, status, started_ns, holder_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    root_run_id,
                    parent_run_id,
                    owner,
                    workspace,
                    definition.agent_id,
                    definition.version,
                    context.turn_id,
                    context.source,
                    AgentRunStatus.RUNNING,
                    context.started_monotonic_ns,
                    self._holder_id,
                ),
            )
        return AgentRun(
            run_id,
            root_run_id,
            parent_run_id,
            owner,
            workspace,
            definition.agent_id,
            definition.version,
            context.turn_id,
            context.source,
            AgentRunStatus.RUNNING,
            None,
        )

    def get(self, run_id: str, *, actor_user_id: str, workspace_scope: str) -> AgentRun | None:
        owner = validate_user_id(actor_user_id)
        workspace = _require_identifier(workspace_scope, "workspace_scope")
        with self._connect(owner) as connection:
            row = self._get_row(connection, owner, workspace, run_id)
            return None if row is None else self._record(row)

    def recent_for_agent(
        self,
        agent_id: str,
        *,
        actor_user_id: str,
        workspace_scope: str,
        is_current_visit: Callable[[], bool] = lambda: True,
        require_current_access: Callable[[], None] | None = None,
    ) -> tuple[tuple[AgentRun, int | None, tuple[ActionState | None, ...] | None, str | None], ...]:
        """Read the last ten runs with action states and recognized monitor provenance."""
        owner = validate_user_id(actor_user_id)
        workspace = _require_identifier(workspace_scope, "workspace_scope")
        agent = _require_identifier(agent_id, "agent_id")
        path = self._journal_path(owner)

        def check_visit() -> None:
            if is_current_visit() is not True:
                raise PermissionError("Agent run history visit ended")

        def check_access() -> None:
            check_visit()
            if require_current_access is not None:
                require_current_access()
                check_visit()

        def check_storage() -> None:
            self._check_storage(path, sqlite_sidecars=True, check_visit=check_visit)
            check_visit()

        check_storage()
        check_access()
        try:
            path.lstat()
        except FileNotFoundError:
            check_storage()
            check_access()
            return ()
        check_access()
        check_storage()
        with closing(
            sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)
        ) as connection:
            check_storage()
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            check_access()
            rows = connection.execute(
                """SELECT * FROM agent_runs
                   WHERE owner_user_id = ? AND workspace_scope = ? AND agent_id = ?
                   ORDER BY rowid DESC LIMIT 10""",
                (owner, workspace, agent),
            ).fetchall()
            check_access()
            columns = self._action_columns(connection)
            check_access()
            has_occurrences = (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_monitor_occurrences'"
                ).fetchone()
                is not None
            )
            history = []
            for row in rows:
                check_visit()
                run = self._record(row)
                count: int | None = None
                outcomes: tuple[ActionState | None, ...] | None = None
                if columns:
                    check_access()
                    count = connection.execute(
                        "SELECT COUNT(*) FROM agent_run_actions WHERE run_id = ?", (run.run_id,)
                    ).fetchone()[0]
                    if "outcome" in columns and count <= MAX_AGENT_TOOL_CALLS:
                        check_access()
                        action_rows = connection.execute(
                            "SELECT outcome FROM agent_run_actions WHERE run_id = ? ORDER BY rowid",
                            (run.run_id,),
                        )
                        outcomes = tuple(
                            ActionState(value) if value in _RECORDED_ACTION_STATES else None
                            for (value,) in action_rows
                        )
                monitor_source: str | None = None
                if has_occurrences:
                    check_access()
                    sources = connection.execute(
                        """SELECT DISTINCT source FROM agent_monitor_occurrences
                           WHERE owner_user_id = ? AND workspace_scope = ?
                             AND source IN (?, ?, ?, ?, ?, ?) AND run_id = ? LIMIT 2""",
                        (
                            owner,
                            workspace,
                            CALENDAR_AGENT_SOURCE,
                            INBOX_AGENT_SOURCE,
                            HOME_LIGHT_AGENT_SOURCE,
                            REPOSITORY_AGENT_SOURCE,
                            TIMER_AGENT_SOURCE,
                            FILE_AGENT_SOURCE,
                            run.run_id,
                        ),
                    ).fetchall()
                    if len(sources) == 1:
                        monitor_source = sources[0][0]
                history.append((run, count, outcomes, monitor_source))
            check_storage()
            check_access()
            return tuple(history)

    def has_monitor_occurrence(
        self,
        occurrence: MonitorOccurrence,
        *,
        actor_user_id: str,
        workspace_scope: str,
        require_current: Callable[[], None] | None = None,
    ) -> bool:
        """Read the durable execution claim within the trusted owner workspace."""
        owner = validate_user_id(actor_user_id)
        workspace = _require_identifier(workspace_scope, "workspace_scope")
        if require_current is not None:
            require_current()
        with self._connect(
            owner, before_open=require_current, before_commit=require_current
        ) as connection:
            if require_current is not None:
                require_current()
            return (
                connection.execute(
                    """SELECT 1 FROM agent_monitor_occurrences
                   WHERE owner_user_id = ? AND workspace_scope = ? AND source = ?
                     AND trigger_id = ? AND (due_at = ? OR source = 'email_inbox_agent')""",
                    (
                        owner,
                        workspace,
                        occurrence.source,
                        occurrence.trigger_id,
                        occurrence.due_at.isoformat(),
                    ),
                ).fetchone()
                is not None
            )

    def has_timer_occurrence(
        self,
        occurrence: MonitorOccurrence,
        *,
        actor_user_id: str,
        require_current: Callable[[], None] | None = None,
    ) -> bool:
        """Check a one-shot timer claim anywhere in the same owner's journal."""
        owner = validate_user_id(actor_user_id)
        if occurrence.source != TIMER_AGENT_SOURCE:
            raise ValueError("a timer occurrence is required")
        if require_current is not None:
            require_current()
        path = self._journal_path(owner)
        self._check_storage(path, sqlite_sidecars=True)
        if not path.is_file():
            return False
        with self._connect(
            owner, before_open=require_current, before_commit=require_current
        ) as connection:
            if require_current is not None:
                require_current()
            return (
                connection.execute(
                    """SELECT 1 FROM agent_monitor_occurrences
                   WHERE owner_user_id = ? AND source = 'timer_agent' AND trigger_id = ?""",
                    (owner, occurrence.trigger_id),
                ).fetchone()
                is not None
            )

    def webhook_occurrence_time(
        self,
        occurrence: MonitorOccurrence,
        *,
        actor_user_id: str,
        require_current_access: Callable[[], None] | None = None,
    ) -> datetime | None:
        """Read the original admission time within one trusted owner's journal."""
        owner = validate_user_id(actor_user_id)
        if occurrence.source != WEBHOOK_AGENT_SOURCE:
            raise ValueError("a webhook occurrence is required")
        path = self._journal_path(owner)
        self._check_storage(path, sqlite_sidecars=True)
        if require_current_access is not None:
            require_current_access()
        if not path.is_file():
            return None
        with closing(
            sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)
        ) as connection:
            self._check_storage(path, sqlite_sidecars=True)
            if require_current_access is not None:
                require_current_access()
            row = connection.execute(
                """SELECT due_at FROM agent_monitor_occurrences
                   WHERE owner_user_id = ? AND source = 'private_webhook_agent' AND trigger_id = ?""",
                (owner, occurrence.trigger_id),
            ).fetchone()
            self._check_storage(path, sqlite_sidecars=True)
            return datetime.fromisoformat(row[0]) if row is not None else None

    def record_action(self, run: AgentRun, action_id: str) -> None:
        """Link a generated lifecycle action before a possible attempt."""
        owner = validate_user_id(run.owner_user_id)
        workspace = _require_identifier(run.workspace_scope, "workspace_scope")
        plan_id, _, step_id = action_id.partition(":")
        is_plan_action = (
            plan_id == run.run_id and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", step_id) is not None
        )
        if not is_plan_action and re.fullmatch(r"tool_[0-9a-f]{32}", action_id) is None:
            raise ValueError("a generated tool action ID is required")
        with self._connect(owner) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_row(connection, owner, workspace, run.run_id)
            if (
                row is None
                or row["turn_id"] != run.turn_id
                or row["status"] != AgentRunStatus.RUNNING
            ):
                raise PermissionError("action requires an active agent run")
            if is_plan_action and (
                row["source"] != TurnSource.ELECTRON or row["parent_run_id"] is not None
            ):
                raise PermissionError("plan actions require a private desktop agent run")
            connection.execute(
                "INSERT INTO agent_run_actions (run_id, action_id) VALUES (?, ?) "
                "ON CONFLICT(run_id, action_id) DO NOTHING",
                (run.run_id, action_id),
            )

    def action_ids(
        self, run_id: str, *, actor_user_id: str, workspace_scope: str
    ) -> tuple[str, ...]:
        """Return owner/workspace-scoped correlation IDs in admission order."""
        owner = validate_user_id(actor_user_id)
        workspace = _require_identifier(workspace_scope, "workspace_scope")
        with self._connect(owner) as connection:
            rows = connection.execute(
                """SELECT action.action_id FROM agent_run_actions AS action
                   JOIN agent_runs AS run ON run.run_id = action.run_id
                   WHERE run.owner_user_id = ? AND run.workspace_scope = ? AND run.run_id = ?
                   ORDER BY action.rowid""",
                (owner, workspace, run_id),
            )
            return tuple(row["action_id"] for row in rows)

    def record_action_outcome(self, run: AgentRun, result: ActionLifecycleSnapshot) -> None:
        """Record only the first terminal lifecycle state for an already linked action."""
        if result.state not in _RECORDED_ACTION_STATES:
            return
        owner = validate_user_id(run.owner_user_id)
        workspace = _require_identifier(run.workspace_scope, "workspace_scope")
        with self._connect(owner) as connection:
            connection.execute(
                """UPDATE agent_run_actions SET outcome = ?
                   WHERE run_id = ? AND action_id = ? AND outcome IS NULL
                     AND EXISTS (SELECT 1 FROM agent_runs
                                 WHERE run_id = ? AND owner_user_id = ? AND workspace_scope = ?
                                   AND turn_id = ?)""",
                (
                    result.state,
                    run.run_id,
                    result.correlation.action_id,
                    run.run_id,
                    owner,
                    workspace,
                    run.turn_id,
                ),
            )

    def reconcile_interrupted(
        self,
        *,
        actor_user_id: str,
        workspace_scope: str | None = None,
        require_current: Callable[[], None] | None = None,
    ) -> tuple[AgentRun, ...]:
        """Mark orphaned running rows interrupted within the requested owner scope.

        A row is orphaned only when its holder store provably no longer exists.
        The claimed monitor occurrence stays claimed, so a replayed scheduler
        occurrence is still suppressed instead of re-attempting uncertain work.
        """
        owner = validate_user_id(actor_user_id)
        workspace = (
            _require_identifier(workspace_scope, "workspace_scope")
            if workspace_scope is not None
            else None
        )
        if require_current is not None:
            require_current()
        with self._connect(
            owner, before_open=require_current, before_commit=require_current
        ) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if require_current is not None:
                require_current()
            rows = connection.execute(
                """SELECT run_id, holder_id FROM agent_runs
                   WHERE owner_user_id = ? AND status = ?
                     AND (? IS NULL OR workspace_scope = ?) ORDER BY rowid""",
                (owner, AgentRunStatus.RUNNING, workspace, workspace),
            ).fetchall()
            verdicts: dict[str | None, bool] = {}
            interrupted: list[str] = []
            for row in rows:
                holder = row["holder_id"]
                if holder not in verdicts:
                    if require_current is not None:
                        require_current()
                    verdicts[holder] = self._holder_is_gone(owner, holder)
                if verdicts[holder]:
                    interrupted.append(row["run_id"])
            if interrupted and require_current is not None:
                require_current()
            for run_id in interrupted:
                connection.execute(
                    "UPDATE agent_runs SET status = ? WHERE run_id = ? AND status = ?",
                    (AgentRunStatus.INTERRUPTED, run_id, AgentRunStatus.RUNNING),
                )
            if interrupted and require_current is not None:
                require_current()
            records = []
            for run_id in interrupted:
                row = connection.execute(
                    "SELECT * FROM agent_runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                records.append(self._record(row))
            # Another workspace can still need the same holder's lock as evidence.
            retired_holders = [
                holder
                for holder, is_gone in verdicts.items()
                if is_gone
                and holder is not None
                and (
                    workspace is None
                    or connection.execute(
                        """SELECT 1 FROM agent_runs
                           WHERE owner_user_id = ? AND status = ? AND holder_id = ? LIMIT 1""",
                        (owner, AgentRunStatus.RUNNING, holder),
                    ).fetchone()
                    is None
                )
            ]
        # A failed database commit must leave the proof available to retry.
        for holder in retired_holders:
            try:
                path = self._holder_lock_path(owner, holder)
                self._check_storage(path)
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return tuple(records)

    def finish(self, run_id: str, event: TurnEvent, *, workspace_scope: str) -> AgentRun:
        """Store the canonical terminal event without retaining event payloads."""
        owner = validate_user_id(event.user_id)
        workspace = _require_identifier(workspace_scope, "workspace_scope")
        if not event.is_terminal:
            raise ValueError("terminal turn event required")
        status = _TERMINAL_STATUS[event.kind]
        with self._connect(owner) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_row(connection, owner, workspace, run_id)
            if row is None or row["turn_id"] != event.turn_id:
                raise PermissionError("turn event does not belong to this run")
            elapsed_ns = event.monotonic_ns - row["started_ns"]
            if elapsed_ns < 0:
                raise ValueError("terminal event predates run")
            duration_ms = elapsed_ns // 1_000_000
            if row["status"] != AgentRunStatus.RUNNING:
                if row["status"] != status or row["duration_ms"] != duration_ms:
                    raise ValueError("run already has a different terminal event")
                return self._record(row)
            connection.execute(
                "UPDATE agent_runs SET status = ?, duration_ms = ? WHERE run_id = ?",
                (status, duration_ms, run_id),
            )
            finished = self._get_row(connection, owner, workspace, run_id)
            if finished is None:
                raise RuntimeError("run disappeared during its terminal update")
            return self._record(finished)
