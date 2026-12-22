"""Authenticated loopback protocol for the persistent Rex Core process."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import tempfile
from collections.abc import Callable
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any

from rex.agents.run import AgentRunStatus
from rex.background.desktop_agent import (
    DESKTOP_AGENT_ACTIVATE_STATES,
    DESKTOP_AGENT_ACTIVATE_TYPE,
    DESKTOP_AGENT_MODEL_STATES,
    DESKTOP_AGENT_MODEL_TYPE,
    DESKTOP_AGENT_MOTION_TYPE,
    DESKTOP_AGENT_TIMEOUT,
    DESKTOP_AGENT_TYPE,
    DESKTOP_FLIGHT_PREVIEW_TYPE,
    DESKTOP_FRAME_LIMIT,
    DESKTOP_FRICTION_REPORT_TYPE,
    DESKTOP_LIGHT_CONFIRM_TIMEOUT,
    DESKTOP_LIGHT_SCHEDULE_TYPE,
    DESKTOP_PROOF_TIMEOUT,
    DESKTOP_SUGGESTION_REVIEW_TYPE,
    DESKTOP_TYPED_PLAN_TYPE,
    MAX_DESKTOP_DIAGNOSTICS_CHARS,
    MAX_DESKTOP_MOTION_PHONES,
    MAX_DESKTOP_REVIEW_ITEM_CHARS,
    MAX_DESKTOP_REVIEW_ITEMS,
    MAX_DESKTOP_TEXT_CHARS,
    desktop_proof,
    is_proof,
    parse_desktop_request,
    parse_plan_step_preview,
    provision_desktop_listener_key,
)
from rex.background.paths import BackgroundPaths
from rex.identity import get_desktop_owner_snapshot, validate_user_id
from rex.proactivity.calendar_monitor import install_resident_calendar_monitor
from rex.runtime.cancellation import TurnCancelledError
from rex.runtime.flight_recorder import EXPORT_SCHEMA, current_flight_recorder
from rex.runtime.foreground import ForegroundActivity
from rex.runtime.invocation import turn_invocation
from rex.runtime.turn import (
    AuthorizationSnapshotRef,
    IdentityResolution,
    ResponseMode,
    TurnContext,
    TurnScope,
    TurnSource,
)
from rex.scheduler import ScheduledLightBinding, ScheduledLightRegistration, Scheduler

logger = logging.getLogger(__name__)

_LOOPBACK_HOST = "127.0.0.1"
_MAX_REQUEST_BYTES = 1024 * 1024
_REQUEST_TIMEOUT_SECONDS = 30.0
_MONITOR_POLL_SECONDS = 5.0
_MAX_TRANSCRIPT_CHARS = 64 * 1024
_MAX_DEVICE_ID_CHARS = 256
_DESKTOP_VISIT_POLL_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class CoreEndpoint:
    """Connection metadata for one local Rex Core instance."""

    host: str
    port: int
    token: str
    pid: int

    def __post_init__(self) -> None:
        if self.host != _LOOPBACK_HOST:
            raise ValueError("Rex Core endpoint must use IPv4 loopback")
        if not isinstance(self.port, int) or not 0 < self.port <= 65535:
            raise ValueError("Rex Core endpoint port is invalid")
        if not isinstance(self.token, str) or len(self.token) < 32:
            raise ValueError("Rex Core endpoint token is invalid")
        if not isinstance(self.pid, int) or self.pid <= 0:
            raise ValueError("Rex Core endpoint pid is invalid")

    def to_dict(self) -> dict[str, object]:
        return {
            "host": self.host,
            "port": self.port,
            "token": self.token,
            "pid": self.pid,
        }

    @classmethod
    def from_dict(cls, payload: object) -> CoreEndpoint:
        if not isinstance(payload, dict):
            raise ValueError("Rex Core endpoint payload must be an object")
        try:
            return cls(
                host=payload["host"],
                port=payload["port"],
                token=payload["token"],
                pid=payload["pid"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Rex Core endpoint payload is invalid") from exc


class CoreServer:
    """Serve one canonical Assistant over authenticated local-only JSONL IPC."""

    def __init__(
        self,
        *,
        assistant_factory: Callable[[], Any],
        paths: BackgroundPaths,
        host: str = _LOOPBACK_HOST,
        serve_agent_monitors: bool = False,
        serve_desktop_agents: bool = False,
        desktop_agent_key: bytes | None = None,
        read_desktop_owner: Callable[[], tuple[str, str] | None] | None = None,
        track_foreground: bool = False,
        resident_dreaming_owner: str | None = None,
    ) -> None:
        if host != _LOOPBACK_HOST:
            raise ValueError("Rex Core may only bind to IPv4 loopback")
        if resident_dreaming_owner is not None:
            if not track_foreground or not serve_agent_monitors:
                raise ValueError(
                    "Resident memory rehearsal requires scheduling and foreground tracking"
                )
            resident_dreaming_owner = validate_user_id(resident_dreaming_owner)
        self._assistant_factory = assistant_factory
        self._paths = paths
        self._host = host
        self._assistant: Any | None = None
        self._server: asyncio.AbstractServer | None = None
        self._endpoint: CoreEndpoint | None = None
        self._closed = asyncio.Event()
        self._lifecycle_lock = asyncio.Lock()
        self._serve_agent_monitors = serve_agent_monitors
        self._monitor_stopping = asyncio.Event()
        self._monitor_task: asyncio.Task[None] | None = None
        self._light_scheduler: Scheduler | None = None
        self._desktop_agent_key = desktop_agent_key
        self._read_desktop_owner = read_desktop_owner
        self._serve_desktop_agents = serve_desktop_agents
        self._foreground = ForegroundActivity(paths.state_dir) if track_foreground else None
        self._resident_dreaming_owner = resident_dreaming_owner

    @property
    def endpoint(self) -> CoreEndpoint | None:
        return self._endpoint

    async def start(self) -> CoreEndpoint:
        async with self._lifecycle_lock:
            if self._endpoint is not None:
                return self._endpoint

            assistant = self._assistant_factory()
            token = secrets.token_urlsafe(32)
            server = await asyncio.start_server(
                partial(self._handle_client, listener_token=token),
                host=self._host,
                port=0,
                limit=_MAX_REQUEST_BYTES + 1,
            )
            try:
                sockets = server.sockets or ()
                if len(sockets) != 1:  # pragma: no cover - platform invariant
                    raise RuntimeError("Rex Core did not receive exactly one listening socket")
                endpoint = CoreEndpoint(
                    self._host, int(sockets[0].getsockname()[1]), token, os.getpid()
                )
                if self._serve_desktop_agents:
                    self._provision_desktop_channel()
                _atomic_write_json(self._paths.core_endpoint_file, endpoint.to_dict())
                _restrict_owner_access(self._paths.core_endpoint_file)
            except BaseException:
                server.close()
                await server.wait_closed()
                raise

            self._assistant = assistant
            self._server = server
            self._endpoint = endpoint
            self._closed.clear()
            if self._serve_agent_monitors:
                self._monitor_stopping.clear()
                self._monitor_task = asyncio.create_task(self._run_agent_monitors())
            return endpoint

    def _provision_desktop_channel(self) -> None:
        self._desktop_agent_key = None
        self._read_desktop_owner = None
        try:
            self._desktop_agent_key = provision_desktop_listener_key(self._paths.state_dir)
        except Exception:
            logger.warning("Desktop agent channel unavailable: protected storage failed")
        else:
            self._read_desktop_owner = get_desktop_owner_snapshot

    async def _run_agent_monitors(self) -> None:
        scheduler = None
        unavailable = False
        while not self._monitor_stopping.is_set():
            try:
                if scheduler is None:
                    candidate = await asyncio.to_thread(Scheduler)
                    assistant = self._require_assistant()
                    monitors = assistant.create_owner_agent_monitors(candidate)
                    core_loop = asyncio.get_running_loop()
                    await asyncio.to_thread(
                        install_resident_calendar_monitor,
                        candidate,
                        is_stopping=self._monitor_stopping.is_set,
                        record_review=getattr(assistant, "record_calendar_review", None),
                        run_agent=partial(monitors.run_calendar_events, core_loop),
                    )
                    monitors.install_callback(core_loop, stopping=self._monitor_stopping)
                    self._install_scheduled_lights(candidate)
                    if self._resident_dreaming_owner is not None and self._foreground is not None:
                        from rex.memory_dreaming import install_resident_dreaming

                        await asyncio.to_thread(
                            install_resident_dreaming,
                            candidate,
                            owner_user_id=self._resident_dreaming_owner,
                            foreground=self._foreground,
                            is_stopping=self._monitor_stopping.is_set,
                        )
                    scheduler = candidate
                    self._light_scheduler = scheduler
                await asyncio.to_thread(scheduler.run_due_jobs, owner_automation_only=True)
            except Exception as exc:
                # Preserve any in-memory settlement state and retry via normal scheduler admission.
                if not unavailable:
                    logger.warning(
                        "Agent monitor scheduling is unavailable (%s)", type(exc).__name__
                    )
                unavailable = True
            else:
                unavailable = False
            try:
                await asyncio.wait_for(self._monitor_stopping.wait(), timeout=_MONITOR_POLL_SECONDS)
            except TimeoutError:
                pass

    def _install_scheduled_lights(self, scheduler: Scheduler) -> None:
        from rex.ha.configured import HAConnection
        from rex.ha.mutation_service import HAMutationService
        from rex.ha.workflow_activation import install_scheduled_light_callback
        from rex.proactivity.unattended import UnattendedAuthority

        def connection_digest() -> str | None:
            connection = HAConnection.read_current()
            return connection.digest() if connection is not None else None

        def service(_owner: str, expected_connection: str) -> HAMutationService:
            connection = HAConnection.read_current()
            if connection is None:
                raise PermissionError("Home Assistant is not configured")
            return connection.mutation_service(expected_connection=expected_connection)

        install_scheduled_light_callback(
            scheduler,
            UnattendedAuthority(),
            service=service,
            current_connection=connection_digest,
            is_stopping=self._monitor_stopping.is_set,
        )

    async def close(self) -> None:
        await self._close()

    async def _close(self, expected: CoreEndpoint | None = None) -> None:
        async with self._lifecycle_lock:
            server = self._server
            endpoint = self._endpoint
            if expected is not None and endpoint is not expected:
                return
            if server is None or endpoint is None:
                self._closed.set()
                return
            self._server = None
            self._endpoint = None
            self._light_scheduler = None
            self._monitor_stopping.set()
            server.close()
            try:
                await server.wait_closed()
                if self._monitor_task is not None:
                    await self._monitor_task
            finally:
                self._monitor_task = None
                try:
                    self._remove_owned_endpoint_file(endpoint)
                finally:
                    self._closed.set()

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        listener_token: str,
    ) -> None:
        shutdown_endpoint = None
        try:
            payload = await _read_request_payload(reader, writer)
            if payload is None:
                return

            if payload.get("type") in (
                DESKTOP_AGENT_TYPE,
                DESKTOP_AGENT_MOTION_TYPE,
                DESKTOP_AGENT_MODEL_TYPE,
                DESKTOP_AGENT_ACTIVATE_TYPE,
                DESKTOP_FLIGHT_PREVIEW_TYPE,
                DESKTOP_FRICTION_REPORT_TYPE,
                DESKTOP_LIGHT_SCHEDULE_TYPE,
                DESKTOP_SUGGESTION_REVIEW_TYPE,
                DESKTOP_TYPED_PLAN_TYPE,
            ):
                await self._serve_desktop_agent(payload, reader, writer, listener_token)
                return

            endpoint = self._authorized_endpoint(payload, listener_token)
            if endpoint is None:
                await _send_json(writer, {"ok": False, "error": "unauthorized"})
                return

            if await self._dispatch_request(payload, endpoint, writer):
                shutdown_endpoint = endpoint
        except Exception:
            # Keep transport errors content-free. Detailed diagnostics belong in
            # process-local logs owned by the Core runtime, not on IPC responses.
            await _send_core_error(writer)
        finally:
            await _close_writer(writer)
            if shutdown_endpoint is not None:
                await self._close(shutdown_endpoint)

    async def _serve_desktop_agent(
        self,
        hello: dict[str, object],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        listener_token: str,
    ) -> None:
        endpoint = self._endpoint
        key = self._desktop_agent_key
        read_owner = self._read_desktop_owner
        client_nonce = hello.get("nonce")
        channel = hello.get("type")
        if not isinstance(channel, str):
            return
        channel_fields = () if channel == DESKTOP_AGENT_TYPE else (channel,)
        denied: dict[str, object] = {"ok": False, "error": "unauthorized"}
        if (
            endpoint is None
            or endpoint.token != listener_token
            or key is None
            or len(key) != 32
            or read_owner is None
            or set(hello) != {"type", "nonce"}
            or not isinstance(client_nonce, str)
            or not is_proof(client_nonce)
        ):
            await _send_json(writer, denied)
            return
        nonce = secrets.token_hex(32)
        await _send_json(
            writer,
            {
                "ok": True,
                "nonce": nonce,
                "proof": desktop_proof(key, "core", *channel_fields, client_nonce, nonce),
            },
        )
        submission = await _read_request_payload(
            reader, writer, timeout=DESKTOP_PROOF_TIMEOUT, max_bytes=DESKTOP_FRAME_LIMIT
        )
        if submission is None:
            return
        proof = submission.get("proof")
        try:
            request = parse_desktop_request(submission.get("request"), channel=channel)
        except ValueError:
            await _send_json(writer, denied)
            return
        if (
            set(submission) != {"request", "proof"}
            or not isinstance(proof, str)
            or not is_proof(proof)
            or not hmac.compare_digest(
                proof, desktop_proof(key, "desktop", *channel_fields, client_nonce, nonce, request)
            )
        ):
            await _send_json(writer, denied)
            return
        owner, generation, agent, workspace, transcript = request
        disconnected = False

        def is_current() -> bool:
            if (
                disconnected
                or reader.at_eof()
                or writer.is_closing()
                or self._endpoint is not endpoint
            ):
                return False
            try:
                return read_owner() == (owner, generation)
            except Exception:
                return False

        if not is_current():
            await _send_json(writer, denied)
            return
        if channel == DESKTOP_FLIGHT_PREVIEW_TYPE:
            recorder = current_flight_recorder()
            trace_preview = (
                recorder.preview_for_owner(owner, latest_only=True, explain=True)
                if recorder is not None
                else {"schema": EXPORT_SCHEMA, "traces": []}
            )
            reply = json.dumps(
                {
                    "schema": trace_preview["schema"],
                    "enabled": recorder is not None,
                    "traces": trace_preview["traces"],
                },
                ensure_ascii=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            if not is_current() or current_flight_recorder() is not recorder:
                await _send_json(writer, denied)
                return
            if len(reply) > MAX_DESKTOP_DIAGNOSTICS_CHARS:
                await _send_json(writer, {"ok": False, "error": "unavailable"})
                return
            await self._send_current_reply(
                writer,
                endpoint,
                {
                    "ok": True,
                    "reply": reply,
                    "proof": desktop_proof(
                        key, "flight_preview_result", client_nonce, nonce, request, reply
                    ),
                },
            )
            return
        if channel == DESKTOP_FRICTION_REPORT_TYPE:
            recorder = current_flight_recorder()
            report = self._require_assistant().review_recent_friction(owner, recorder)
            reply = json.dumps(report, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            if not is_current() or current_flight_recorder() is not recorder:
                await _send_json(writer, denied)
                return
            if len(reply) > MAX_DESKTOP_DIAGNOSTICS_CHARS:
                await _send_json(writer, {"ok": False, "error": "unavailable"})
                return
            await self._send_current_reply(
                writer,
                endpoint,
                {
                    "ok": True,
                    "reply": reply,
                    "proof": desktop_proof(
                        key, "friction_report_result", client_nonce, nonce, request, reply
                    ),
                },
            )
            return
        if channel == DESKTOP_SUGGESTION_REVIEW_TYPE:
            review_current = True
            try:
                async with asyncio.timeout(DESKTOP_PROOF_TIMEOUT):
                    items = await asyncio.to_thread(
                        self._require_assistant().review_deferred_contextual_suggestions,
                        owner,
                        is_current_visit=lambda: review_current and is_current(),
                    )
            finally:
                # Leaving the await does not stop an outstanding worker thread.
                review_current = False
            reply = json.dumps(
                [item for item in items if 0 < len(item) <= MAX_DESKTOP_REVIEW_ITEM_CHARS][
                    :MAX_DESKTOP_REVIEW_ITEMS
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if len(reply) > MAX_DESKTOP_TEXT_CHARS:
                await _send_json(writer, {"ok": False, "error": "unavailable"})
                return
            if not is_current():
                await _send_json(writer, denied)
                return
            await self._send_current_reply(
                writer,
                endpoint,
                {
                    "ok": True,
                    "reply": reply,
                    "proof": desktop_proof(
                        key, "suggestion_review_result", client_nonce, nonce, request, reply
                    ),
                },
            )
            return
        if channel == DESKTOP_AGENT_MODEL_TYPE:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + DESKTOP_PROOF_TIMEOUT
            retired = Event()

            def can_observe() -> bool:
                return not retired.is_set() and loop.time() < deadline and is_current()

            try:
                async with asyncio.timeout_at(deadline):
                    state = await asyncio.to_thread(
                        self._require_assistant().inspect_agent_draft_model,
                        owner=owner,
                        agent_id=agent,
                        workspace_scope=workspace,
                        revision=transcript,
                        is_current_visit=can_observe,
                    )
                if state not in DESKTOP_AGENT_MODEL_STATES or not can_observe():
                    await _send_json(writer, denied)
                    return
            except PermissionError:
                await _send_json(writer, denied)
                return
            finally:
                # The observation thread can outlive its await.
                retired.set()
            await self._send_current_reply(
                writer,
                endpoint,
                {
                    "ok": True,
                    "reply": state,
                    "proof": desktop_proof(
                        key, "model_result", client_nonce, nonce, request, state
                    ),
                },
            )
            return
        if channel == DESKTOP_AGENT_ACTIVATE_TYPE:
            activate = self._require_assistant().activate_confirmed_agent_draft
            loop = asyncio.get_running_loop()
            deadline = loop.time() + DESKTOP_PROOF_TIMEOUT
            retired = Event()

            def can_activate() -> bool:
                return not retired.is_set() and loop.time() < deadline and is_current()

            async def watch_activation() -> None:
                try:
                    await reader.read(1)
                finally:
                    retired.set()

            watch = asyncio.create_task(watch_activation())
            activation_work = asyncio.create_task(
                asyncio.to_thread(
                    activate,
                    owner=owner,
                    agent_id=agent,
                    workspace_scope=workspace,
                    confirmed_activation=transcript,
                    is_current_visit=can_activate,
                )
            )
            try:
                await asyncio.wait(
                    {watch, activation_work},
                    timeout=DESKTOP_PROOF_TIMEOUT,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not activation_work.done() or not can_activate():
                    await _send_json(writer, denied)
                    return
                state = activation_work.result()
                if state not in DESKTOP_AGENT_ACTIVATE_STATES or not can_activate():
                    await _send_json(writer, denied)
                    return
                await self._send_current_reply(
                    writer,
                    endpoint,
                    {
                        "ok": True,
                        "reply": state,
                        "proof": desktop_proof(
                            key, "activation_result", client_nonce, nonce, request, state
                        ),
                    },
                )
            except PermissionError:
                await _send_json(writer, denied)
            finally:
                retired.set()
                watch.cancel()
                activation_work.cancel()
                await asyncio.gather(watch, activation_work, return_exceptions=True)
            return
        context = TurnContext.create(
            user_id=owner,
            scope=TurnScope.USER,
            source=TurnSource.ELECTRON,
            device_id=None,
            response_mode=ResponseMode.SCREEN,
            authorization=AuthorizationSnapshotRef(
                "rex-policy:existing-runtime", "rex-permissions:desktop-owner"
            ),
            identity_resolution=IdentityResolution.EXPLICIT,
            timeout_seconds=DESKTOP_AGENT_TIMEOUT,
        )
        if channel == DESKTOP_TYPED_PLAN_TYPE:
            await self._serve_typed_plan(
                reader,
                writer,
                endpoint,
                context,
                transcript,
                request,
                is_current,
                key,
                client_nonce,
                nonce,
            )
            return
        if channel == DESKTOP_LIGHT_SCHEDULE_TYPE:
            await self._serve_light_schedule(
                reader,
                writer,
                endpoint,
                context,
                agent,
                workspace,
                is_current,
                key,
                client_nonce,
                nonce,
            )
            return
        assistant = self._require_assistant()
        if channel == DESKTOP_AGENT_MOTION_TYPE:
            from rex.mobile_api.db import default_users_db_path
            from rex.mobile_api.device_capabilities import reviewed_motion_targets

            async with asyncio.timeout(DESKTOP_PROOF_TIMEOUT):
                revision, workspace_revision = await asyncio.to_thread(
                    assistant.review_desktop_agent_motion, owner, agent, workspace, is_current
                )
                targets = await asyncio.to_thread(
                    reviewed_motion_targets,
                    default_users_db_path(),
                    owner,
                    limit=MAX_DESKTOP_MOTION_PHONES,
                )
            if not is_current():
                return
            preview = json.dumps({"phones": [label for _, label in targets]}, ensure_ascii=False)
            await self._send_current_reply(
                writer,
                endpoint,
                {
                    "preview": preview,
                    "proof": desktop_proof(key, "preview", client_nonce, nonce, preview),
                },
            )
            confirmation = await _read_request_payload(
                reader, writer, timeout=DESKTOP_LIGHT_CONFIRM_TIMEOUT, max_bytes=128
            )
            if confirmation is None:
                return
            proof, selection = confirmation.get("proof"), confirmation.get("selection")
            if (
                set(confirmation) != {"proof", "selection"}
                or type(selection) is not int
                or not 0 <= selection < len(targets)
                or not isinstance(proof, str)
                or not is_proof(proof)
                or not hmac.compare_digest(
                    proof,
                    desktop_proof(key, "motion_confirm", client_nonce, nonce, preview, selection),
                )
                or not is_current()
            ):
                await _send_json(writer, denied)
                return
            binding, _ = targets[selection]
            operation = assistant.invoke_reviewed_desktop_motion(
                context,
                agent_id=agent,
                workspace_scope=workspace,
                binding=binding,
                reviewed_revision=revision,
                reviewed_workspace_revision=workspace_revision,
                is_current_visit=is_current,
            )
        else:
            operation = assistant.invoke_desktop_agent(
                context,
                agent_id=agent,
                workspace_scope=workspace,
                transcript=transcript,
                is_current_visit=is_current,
            )

        async def watch_visit() -> None:
            nonlocal disconnected
            while is_current():
                try:
                    await asyncio.wait_for(reader.read(1), _DESKTOP_VISIT_POLL_SECONDS)
                except TimeoutError:
                    continue
                except ConnectionError:
                    # A reset retires the visit just like a clean EOF.
                    disconnected = True
                    return
                disconnected = True
                return

        with self._foreground.track_workers() if self._foreground else nullcontext():
            watch = asyncio.create_task(watch_visit())
            work: asyncio.Task[Any] = asyncio.create_task(operation)
            try:
                await asyncio.wait({watch, work}, return_when=asyncio.FIRST_COMPLETED)
                if watch.done() or not is_current():
                    context.cancellation.cancel("desktop_visit_ended")
                    work.cancel()
                    await _send_json(writer, denied)
                    return
                run, reply = work.result()
                if (
                    run.status != AgentRunStatus.COMPLETED
                    or not isinstance(reply, str)
                    or len(reply) > MAX_DESKTOP_TEXT_CHARS
                ):
                    await _send_json(writer, {"ok": False, "error": "core_error"})
                    return
                if channel == DESKTOP_AGENT_MOTION_TYPE:
                    async with asyncio.timeout(DESKTOP_PROOF_TIMEOUT):
                        current_revision, _ = await asyncio.to_thread(
                            assistant.review_desktop_agent_motion,
                            owner,
                            agent,
                            workspace,
                            is_current,
                            binding=binding,
                            expected_workspace_revision=workspace_revision,
                        )
                    if current_revision != revision:
                        await _send_json(writer, denied)
                        return
                proof = (
                    desktop_proof(
                        key,
                        "motion_result",
                        client_nonce,
                        nonce,
                        request,
                        preview,
                        selection,
                        reply,
                    )
                    if channel == DESKTOP_AGENT_MOTION_TYPE
                    else desktop_proof(key, "result", client_nonce, nonce, reply)
                )
                if is_current():
                    await self._send_current_reply(
                        writer, endpoint, {"ok": True, "reply": reply, "proof": proof}
                    )
                else:
                    await _send_json(writer, denied)
            except (PermissionError, TurnCancelledError):
                await _send_json(writer, denied)
            finally:
                if not work.done():
                    context.cancellation.cancel("desktop_visit_ended")
                    work.cancel()
                watch.cancel()
                await asyncio.gather(watch, work, return_exceptions=True)

    async def _serve_typed_plan(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        endpoint: CoreEndpoint,
        context: TurnContext,
        objective: str,
        request: tuple[str, str, str, str, str],
        is_current: Callable[[], bool],
        key: bytes,
        client_nonce: str,
        nonce: str,
    ) -> None:
        """Run one owner plan in a worker; at most one exact step review per connection."""
        from rex.background.plan_review import SingleRoundReview

        denied: dict[str, object] = {"ok": False, "error": "unauthorized"}
        assistant = self._require_assistant()
        run_plan = getattr(assistant, "run_reviewed_desktop_plan", None)
        if not callable(run_plan):
            await _send_json(writer, {"ok": False, "error": "unavailable"})
            return
        frames: asyncio.Queue[bytes | None] = asyncio.Queue()
        disconnected = Event()
        reviewing = Event()

        def visit_current() -> bool:
            return not disconnected.is_set() and is_current()

        async def read_frames() -> None:
            # The only reader: a frame outside a review, EOF or reset ends the visit.
            try:
                while True:
                    raw = await reader.readuntil(b"\n")
                    if not reviewing.is_set():
                        break
                    frames.put_nowait(raw)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                pass
            disconnected.set()
            frames.put_nowait(None)

        async def exchange(preview: str) -> bool:
            parse_plan_step_preview(preview)
            if not visit_current():
                return False
            reviewing.set()
            try:
                await self._send_current_reply(
                    writer,
                    endpoint,
                    {
                        "preview": preview,
                        "proof": desktop_proof(key, "plan_preview", client_nonce, nonce, preview),
                    },
                )
                raw = await asyncio.wait_for(frames.get(), DESKTOP_LIGHT_CONFIRM_TIMEOUT)
            finally:
                reviewing.clear()
            if raw is None or len(raw) > 512:
                return False
            frame = json.loads(raw)
            proof = frame.get("proof") if isinstance(frame, dict) else None
            return (
                isinstance(frame, dict)
                and set(frame) == {"proof"}
                and isinstance(proof, str)
                and is_proof(proof)
                and hmac.compare_digest(
                    proof, desktop_proof(key, "plan_confirm", client_nonce, nonce, preview)
                )
                and visit_current()
            )

        review = SingleRoundReview(asyncio.get_running_loop(), exchange)
        reads = asyncio.create_task(read_frames())
        work = asyncio.create_task(
            asyncio.to_thread(
                run_plan,
                context,
                objective=objective,
                confirm=review.confirm,
                is_current_visit=visit_current,
            )
        )
        try:
            while not work.done():
                await asyncio.wait({work}, timeout=_DESKTOP_VISIT_POLL_SECONDS)
                if not visit_current():
                    context.cancellation.cancel("desktop_visit_ended")
                    await _send_json(writer, denied)
                    return
            reply = work.result()
            if not isinstance(reply, str) or not 0 < len(reply) <= MAX_DESKTOP_TEXT_CHARS:
                await _send_json(writer, {"ok": False, "error": "core_error"})
                return
            if not visit_current():
                await _send_json(writer, denied)
                return
            await self._send_current_reply(
                writer,
                endpoint,
                {
                    "ok": True,
                    "reply": reply,
                    "proof": desktop_proof(key, "plan_result", client_nonce, nonce, request, reply),
                },
            )
        except (PermissionError, TurnCancelledError):
            await _send_json(writer, denied)
        finally:
            if not work.done():
                context.cancellation.cancel("desktop_visit_ended")
            reads.cancel()
            await asyncio.gather(reads, return_exceptions=True)
            # The worker observes cancellation at its next canonical boundary.
            await asyncio.gather(work, return_exceptions=True)

    async def _serve_light_schedule(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        endpoint: CoreEndpoint,
        context: TurnContext,
        approval_id: str,
        step_digest: str,
        is_current: Callable[[], bool],
        key: bytes,
        client_nonce: str,
        nonce: str,
    ) -> None:
        from urllib.parse import urlsplit

        from rex.ha.configured import HAConnection
        from rex.ha.workflow_activation import (
            grant_reviewed_light_schedule,
            preview_reviewed_light_schedule,
            register_reviewed_light_schedule,
        )
        from rex.proactivity.unattended import UnattendedAuthority

        scheduler = self._light_scheduler
        connection = await asyncio.to_thread(HAConnection.read_current) if scheduler else None
        if scheduler is None or connection is None or not is_current():
            raise PermissionError("Light scheduling is unavailable")
        url = connection.base_url
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.port == 0
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or "\\" in parsed.netloc
            or len(url) > 512
            or any(not 33 <= ord(char) <= 126 for char in url)
        ):
            raise ValueError("Invalid Home Assistant address")
        first_run = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(minutes=5)
        binding = ScheduledLightBinding(
            approval_id, step_digest, first_run, 3600, connection.digest()
        )
        description = await asyncio.to_thread(preview_reviewed_light_schedule, context, binding)
        if not is_current():
            raise PermissionError("Desktop visit is no longer current")
        preview = json.dumps(
            {
                "description": description,
                "connection": url,
                "tlsVerified": parsed.scheme == "https" and connection.verify_ssl,
                "firstRun": first_run.isoformat(),
                "intervalSeconds": binding.interval_seconds,
            }
        )
        await self._send_current_reply(
            writer,
            endpoint,
            {
                "preview": preview,
                "proof": desktop_proof(key, "preview", client_nonce, nonce, preview),
            },
        )
        confirmation = await _read_request_payload(
            reader, writer, timeout=DESKTOP_LIGHT_CONFIRM_TIMEOUT, max_bytes=128
        )
        if confirmation is None:
            return
        proof = confirmation.get("proof")
        if (
            set(confirmation) != {"proof"}
            or not isinstance(proof, str)
            or not hmac.compare_digest(
                proof, desktop_proof(key, "confirm", client_nonce, nonce, preview)
            )
            or not is_current()
        ):
            raise PermissionError("Light scheduling confirmation is unavailable")

        # The worker checks live owner state and a visit flag set by the event loop.
        disconnected = Event()

        def current_owner() -> bool:
            return (
                not disconnected.is_set() and not self._monitor_stopping.is_set() and is_current()
            )

        def connection_digest() -> str | None:
            current = HAConnection.read_current()
            return current.digest() if current is not None else None

        def register() -> None:
            authority = UnattendedAuthority()
            grant = grant_reviewed_light_schedule(
                context,
                binding,
                authority=authority,
                has_current_consent=lambda _: current_owner(),
                current_connection=connection_digest,
            )
            try:
                register_reviewed_light_schedule(
                    context,
                    binding,
                    grant.grant_id,
                    authority=authority,
                    scheduler=scheduler,
                    is_current_owner=current_owner,
                    current_connection=connection_digest,
                )
            except Exception:
                try:
                    authority.revoke(
                        owner_user_id=context.user_id,
                        actor_user_id=context.user_id,
                        grant_id=grant.grant_id,
                    )
                finally:
                    registration = ScheduledLightRegistration(
                        context.user_id, grant.grant_id, binding
                    )
                    scheduler.remove_job(registration.job_id)
                raise

        async def watch_confirmation() -> None:
            try:
                while is_current():
                    try:
                        await asyncio.wait_for(reader.read(1), _DESKTOP_VISIT_POLL_SECONDS)
                    except TimeoutError:
                        continue
                    return
            finally:
                disconnected.set()

        watch = asyncio.create_task(watch_confirmation())
        work = asyncio.create_task(asyncio.to_thread(register))
        try:
            await asyncio.wait({watch, work}, return_when=asyncio.FIRST_COMPLETED)
            if not current_owner():
                context.cancellation.cancel("desktop_visit_ended")
                return
            work.result()
            reply = "scheduled"
            await self._send_current_reply(
                writer,
                endpoint,
                {
                    "ok": True,
                    "reply": reply,
                    "proof": desktop_proof(key, "result", client_nonce, nonce, reply),
                },
            )
        finally:
            watch.cancel()
            await asyncio.gather(watch, work, return_exceptions=True)

    def _authorized_endpoint(
        self, payload: dict[str, object], listener_token: str
    ) -> CoreEndpoint | None:
        endpoint = self._endpoint
        token = payload.get("token")
        if (
            endpoint is None
            or endpoint.token != listener_token
            or not isinstance(token, str)
            or not token.isascii()
            or not hmac.compare_digest(token, endpoint.token)
        ):
            return None
        return endpoint

    async def _dispatch_request(
        self,
        payload: dict[str, object],
        endpoint: CoreEndpoint,
        writer: asyncio.StreamWriter,
    ) -> bool:
        request_type = payload.get("type")
        if request_type == "health":
            await _send_json(
                writer,
                {"ok": True, "state": "ready", "pid": endpoint.pid},
            )
            return False
        if request_type == "shutdown":
            await _send_json(writer, {"ok": True})
            return True
        if request_type in ("turn", "stream_turn"):
            request = _parse_turn_request(payload)
            if request is None:
                await _send_json(writer, {"ok": False, "error": "invalid_request"})
                return False
            with self._foreground.enter() if self._foreground else nullcontext():
                if request_type == "turn":
                    reply = await self._run_turn(request)
                    await self._send_current_reply(writer, endpoint, {"ok": True, "reply": reply})
                else:
                    await self._stream_turn(request, writer, endpoint)
            return False

        await _send_json(writer, {"ok": False, "error": "invalid_request"})
        return False

    async def _send_current_reply(
        self, writer: asyncio.StreamWriter, endpoint: CoreEndpoint, payload: dict[str, object]
    ) -> bool:
        if self._endpoint is not endpoint:
            await _send_json(writer, {"ok": False, "error": "unauthorized"})
            return False
        await _send_json(writer, payload)
        return True

    async def _run_turn(self, request: _TurnRequest) -> str:
        assistant = self._require_assistant()
        with turn_invocation(
            TurnSource.VOICE,
            device_id=request.origin_device_id,
            identity_resolution=request.identity_resolution,
        ):
            reply = await assistant.generate_reply(
                request.transcript,
                voice_mode=request.voice_mode,
                active_user_id=request.active_user_id,
            )
        if not isinstance(reply, str):
            raise TypeError("Assistant reply must be text")
        return reply

    async def _stream_turn(
        self,
        request: _TurnRequest,
        writer: asyncio.StreamWriter,
        endpoint: CoreEndpoint,
    ) -> None:
        assistant = self._require_assistant()
        with turn_invocation(
            TurnSource.VOICE,
            device_id=request.origin_device_id,
            identity_resolution=request.identity_resolution,
        ):
            replies = assistant.stream_reply(
                request.transcript,
                voice_mode=request.voice_mode,
                active_user_id=request.active_user_id,
            )
            async with aclosing(replies) as stream:
                async for chunk in stream:
                    if not isinstance(chunk, str):
                        raise TypeError("Assistant stream chunk must be text")
                    if not await self._send_current_reply(
                        writer, endpoint, {"ok": True, "type": "chunk", "text": chunk}
                    ):
                        return
        await self._send_current_reply(writer, endpoint, {"ok": True, "type": "done"})

    def _require_assistant(self) -> Any:
        if self._assistant is None:  # pragma: no cover - start() invariant
            raise RuntimeError("Rex Core server is not started")
        return self._assistant

    def _remove_owned_endpoint_file(self, endpoint: CoreEndpoint) -> None:
        path = self._paths.core_endpoint_file
        if not path.exists():
            return
        try:
            stored = CoreEndpoint.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, json.JSONDecodeError):
            return
        if stored.pid == endpoint.pid and hmac.compare_digest(stored.token, endpoint.token):
            path.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class _TurnRequest:
    transcript: str
    voice_mode: bool
    active_user_id: str
    origin_device_id: str | None
    identity_resolution: IdentityResolution


async def _read_request_payload(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    timeout: float = _REQUEST_TIMEOUT_SECONDS,
    max_bytes: int = _MAX_REQUEST_BYTES,
) -> dict[str, object] | None:
    try:
        line = await asyncio.wait_for(reader.readuntil(b"\n"), timeout=timeout)
    except asyncio.LimitOverrunError:
        await _send_json(writer, {"ok": False, "error": "request_too_large"})
        return None
    except (asyncio.IncompleteReadError, TimeoutError):
        await _send_json(writer, {"ok": False, "error": "invalid_request"})
        return None

    if len(line) - 1 > max_bytes:
        await _send_json(writer, {"ok": False, "error": "request_too_large"})
        return None
    try:
        payload = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_unique_request_fields,
            parse_constant=_invalid_request_constant,
        )
    except (ValueError, RecursionError):
        await _send_json(writer, {"ok": False, "error": "invalid_request"})
        return None
    if not isinstance(payload, dict):
        await _send_json(writer, {"ok": False, "error": "invalid_request"})
        return None
    return payload


def _unique_request_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate Core request field")
    return fields


def _invalid_request_constant(_: str) -> None:
    raise ValueError("Invalid Core JSON constant")


def _parse_turn_request(payload: dict[str, object]) -> _TurnRequest | None:
    transcript = payload.get("transcript")
    voice_mode = payload.get("voice_mode", True)
    active_user_id = payload.get("active_user_id")
    origin_device_id = payload.get("origin_device_id")
    identity_value = payload.get("identity_resolution", IdentityResolution.UNKNOWN.value)

    if (
        not isinstance(transcript, str)
        or not transcript.strip()
        or len(transcript) > _MAX_TRANSCRIPT_CHARS
        or not isinstance(voice_mode, bool)
        or not isinstance(active_user_id, str)
        or not isinstance(identity_value, str)
    ):
        return None
    try:
        active_user_id = validate_user_id(active_user_id)
        identity_resolution = IdentityResolution(identity_value)
    except (TypeError, ValueError):
        return None
    if origin_device_id is not None:
        if (
            not isinstance(origin_device_id, str)
            or not origin_device_id.strip()
            or len(origin_device_id) > _MAX_DEVICE_ID_CHARS
        ):
            return None
    return _TurnRequest(
        transcript=transcript,
        voice_mode=voice_mode,
        active_user_id=active_user_id,
        origin_device_id=origin_device_id,
        identity_resolution=identity_resolution,
    )


async def _send_json(writer: asyncio.StreamWriter, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
    writer.write(encoded)
    await writer.drain()


async def _send_core_error(writer: asyncio.StreamWriter) -> None:
    if writer.is_closing():
        return
    try:
        await _send_json(writer, {"ok": False, "error": "core_error"})
    except (ConnectionError, OSError, RuntimeError):
        return


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionError, OSError, RuntimeError):
        return


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, separators=(",", ":"), ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _restrict_owner_access(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        # Windows ACL hardening belongs to the install/runtime task. The token
        # remains mandatory even when chmod semantics are unavailable.
        return
