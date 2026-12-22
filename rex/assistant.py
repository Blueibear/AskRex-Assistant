"""Async assistant orchestration."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .actions.dispatcher import _UNDO_PATTERN, ActionResult
from .assistant_errors import ConfigurationError, IdentityRequiredError
from .calendar_service import get_calendar_service
from .config import Settings, settings, transcripts_permitted
from .context.budget import (
    ContextBudgetExceeded,
    ModelContextBudget,
    resolve_model_budget,
    tokenizer_counter,
)
from .context.revisions import ContextCacheRequest
from .followup_engine import FollowupEngine
from .ha_bridge import HABridge
from .history_store import HistoryStore
from .identity import validate_user_id
from .latency import LatencyTrace
from .llm_client import LanguageModel
from .memory import trim_history
from .model_router import ModelRouteDecision, ModelRouter
from .plugins import PluginSpec
from .provider_reliability import classify_provider_failure
from .runtime.events import EventKind, EventObserver, TurnEvent, TurnEventStream
from .runtime.foreground import foreground_to_thread
from .runtime.invocation import current_turn_invocation
from .runtime.turn import (
    AuthorizationSnapshotRef,
    ResponseMode,
    TurnContext,
    TurnScope,
)
from .runtime.turn_engine import TurnEngine
from .runtime_paths import household_data_path

if TYPE_CHECKING:
    from rex.agents.definition import AgentDefinition
    from rex.agents.invocation import AgentAuthorizer
    from rex.agents.run import AgentRun, AgentRunStore
    from rex.agents.runtime import AgentRuntime
    from rex.agents.store import AgentDefinitionStore
    from rex.calendar_service import CalendarEvent
    from rex.context.situational import SituationalSnapshot
    from rex.context.source_policy import ContextSourcePolicy
    from rex.mobile_api.device_capabilities import DeviceBinding
    from rex.proactivity.scheduled_monitor import OwnerAgentMonitors
    from rex.proactivity.unattended import UnattendedAuthority
    from rex.procedural_memory import ProcedureRecord
    from rex.runtime.flight_recorder import FlightRecorder
    from rex.scheduler import Scheduler
    from rex.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# Deterministic fail-closed error for private operations without an identity
# (issue #303).  Must never include paths, credentials, or other user IDs.
_IDENTITY_REQUIRED_MESSAGE = (
    "No user identity is bound for this operation. "
    "Construct Assistant(user_id=...) or pass active_user_id with the request."
)

_DESKTOP_AGENT_CLOCK = re.compile(
    r"(?:what +time +is +it|what(?:'s| +is) +the +time|current +time)"
    r"(?: +in +([a-z][a-z .,'-]{0,79}?))? *[?!.]?",
    re.IGNORECASE | re.ASCII,
)
_DESKTOP_AGENT_PLAN = re.compile(r"/plan(?:\s|$)", re.IGNORECASE | re.ASCII)

__all__ = [
    "Assistant",
    "ConversationTurn",
    "FollowupEngine",
    "_UNDO_PATTERN",
    "get_calendar_service",
]

_UNVERIFIED_ACTION_CLAIM_PATTERNS = (
    re.compile(
        r"\bi(?:'ve| have| just)?\s+"
        r"(?:added|put|saved|sent|scheduled|set|changed|updated|deleted|removed)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:done|okay|sure)[,.\s]+(?:i(?:'ve| have| just)\s+)?"
        r"(?:added|put|saved|sent|scheduled|set|changed|updated|deleted|removed)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:it|that|this)\s+(?:has\s+been|was)\s+"
        r"(?:added|put|saved|sent|scheduled|set|changed|updated|deleted|removed)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i(?:'ve| have| just)|done|okay|sure)[^.!?\n]{0,80}"
        r"\bcreated\s+(?:an?\s+)?(?:event|task|reminder|calendar|file|note)\b",
        re.IGNORECASE,
    ),
)
_TOOL_REQUEST_PREFIX = "TOOL_REQUEST:"
_ACTION_CLAIM_STREAM_PREFIXES = (
    "i",
    "i'",
    "i have",
    "i've",
    "i just",
    "i added",
    "done",
    "okay",
    "sure",
    "it",
    "that",
    "this",
)


@dataclass
class ConversationTurn:
    speaker: str
    text: str


class Assistant:
    """Coordinate wake-word, transcription, language model, and plugins."""

    supports_local_timer_selection = True

    def __init__(
        self,
        *,
        history_limit: int | None = None,
        plugins: Iterable[PluginSpec] | None = None,
        settings_obj: Settings | None = None,
        transcripts_dir: str | Path | None = None,
        user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        self._settings = settings_obj or settings
        self._llm = LanguageModel(config=self._settings)

        # Identity binding (issue #303): an omitted user_id leaves the
        # instance explicitly unbound.  A missing identity never becomes
        # "default" and never inherits settings.user_id — private requests
        # on an unbound instance must supply a validated active_user_id.
        # Explicit user_id="default" remains a valid, deliberate selection
        # of the profile named "default".
        self._user_id: str | None = validate_user_id(user_id) if user_id is not None else None
        self._conversation_id = conversation_id

        # Per-user in-memory history windows keyed by user id (issue #303).
        # ``self._history`` is a property that resolves to the current
        # ``self._user_id``'s list, so identified-speaker requests never see
        # another user's turns.
        self._histories: dict[str, list[ConversationTurn]] = {}
        self._history_limit = history_limit or self._settings.max_memory_items
        self._plugins = list(plugins or [])
        self._transcripts_dir = Path(transcripts_dir or self._settings.transcripts_dir)

        # Conversation history persistence.  Creating the store handle is a
        # neutral operation; per-user rows are only read once an identity is
        # bound.
        self._history_store: HistoryStore | None = None
        self._prune_timer: threading.Timer | None = None
        if getattr(self._settings, "persist_history", True):
            try:
                db_path = getattr(self._settings, "history_db_path", None)
                if db_path is None:
                    db_path = household_data_path("history.db")
                self._history_store = HistoryStore(db_path=db_path)
                if self._user_id is not None:
                    # Preload the last 50 turns into in-memory history
                    stored = self._history_store.load_history(
                        self._user_id, limit=50, conversation_id=self._conversation_id
                    )
                    self._history = [
                        ConversationTurn(speaker=row["role"], text=row["content"]) for row in stored
                    ]
                    # Run an initial prune at startup and schedule daily repeats
                    self._schedule_daily_prune()
            except Exception as exc:
                logger.warning("Failed to initialize HistoryStore: %s", exc)
                self._history_store = None

        # Follow-up engine for natural conversation cues (US-018: init extracted
        # to followup_engine).  Follow-up sessions are user-private state, so an
        # unbound assistant defers initialization until a request arrives with a
        # validated identity (see _ensure_followup_session).
        self._followup_lock = asyncio.Lock()
        self._followup_engine: Any = None
        self._pending_followups: dict[str, str | None] = {}
        self._followup_sessions: set[str] = set()
        self._followup_bootstrap_pending = self._user_id is None
        if self._user_id is not None:
            from .followup_engine import init_followup_engine as _init_fe

            self._followup_engine, _pending = _init_fe(self._settings, self._user_id)
            self._pending_followups[self._user_id] = _pending
            self._followup_sessions.add(self._user_id)

        # Model router for task-category-based model selection.
        # Pass routing config so the router can probe Ollama availability at init.
        _routing_cfg = getattr(self._settings, "model_routing", None)
        _llm_cfg = getattr(self._settings, "llm", None)
        self._router = ModelRouter(
            ollama_base_url=getattr(_llm_cfg, "ollama_url", ModelRouter._DEFAULT_OLLAMA_URL),
            routing_config=_routing_cfg,
            routing_mode=getattr(_llm_cfg, "llm_routing_mode", "local_preferred"),
            provider=getattr(_llm_cfg, "llm_provider", ""),
            ollama_use_cloud=getattr(self._settings, "ollama_use_cloud", False),
        )

        # Canonical turn runtime. Surfaces remain adapters; generate_reply owns
        # the shared non-streaming orchestration path from US-095 onward.
        self._turn_engine = TurnEngine()
        self._turn_event_observer: EventObserver | None = None
        # Innovation C4: install the content-free flight recorder only when enabled.
        from rex.runtime.flight_recorder import install_from_settings  # noqa: PLC0415

        install_from_settings(self._settings)

        # Route all tool calls through OpenClaw ToolBridge (US-P7-008)
        from .openclaw.tool_bridge import ToolBridge

        self._tool_router_fn = ToolBridge().route_if_tool_request

        # Skill trainer, registry, and router (US-SK-003, US-SK-004)
        from .skills.registry import SkillRegistry
        from .skills.router import SkillRouter
        from .skills.trainer import SkillTrainer

        _skills_path = getattr(self._settings, "skills_path", None)
        self._skill_registry = SkillRegistry(skills_path=_skills_path)
        self._skill_trainer = SkillTrainer()
        self._skill_router = SkillRouter(self._skill_registry)

        # Auto tool dispatcher (US-TD-002). Dynamic OpenClaw discovery updates
        # the same canonical capability registry before the dispatcher is built.
        from .openclaw.capability_sync import initialize_openclaw_capability_sync
        from .tools.dispatcher import ToolDispatcher
        from .tools.registry import get_default_registry

        tool_registry = get_default_registry()
        initialize_openclaw_capability_sync(
            self._settings,
            registry=tool_registry.capability_registry,
            tool_registry=tool_registry,
        )
        self._tool_dispatcher = ToolDispatcher(tool_registry, config=self._settings)

        # First-class timers and alarms (US-120) use one process-wide,
        # deadline-driven runtime. Starting it with Assistant startup restores
        # persisted deadlines and reconciles overdue items after a restart.
        from .timekeeping.runtime import ensure_timekeeping_runtime

        self._timekeeping_runtime = ensure_timekeeping_runtime()

        # Shopping list voice handler (US-SL-002)
        from .shopping_list import ShoppingList
        from .shopping_list_handler import ShoppingListHandler

        _sl_path = getattr(self._settings, "shopping_list_path", None)
        _shopping_list = ShoppingList(path=_sl_path) if _sl_path else ShoppingList()
        self._shopping_list_handler: ShoppingListHandler | None = ShoppingListHandler(
            _shopping_list
        )

        # Music Assistant provider client remains available only behind the
        # canonical media adapter. Conversational routing never calls it directly.
        from .integrations.music_assistant import MusicAssistantClient

        _ma_url = getattr(self._settings, "music_assistant_url", None)
        _ma_token = getattr(self._settings, "music_assistant_token", None)
        _ma_client = MusicAssistantClient(base_url=_ma_url, token=_ma_token)
        self._music_assistant_client = _ma_client
        self._music_handler = None

        # Device state query handler (US-028)
        from .ha.state_handler import DeviceStateHandler

        _ha_url = getattr(self._settings, "ha_base_url", None)
        _ha_token = getattr(self._settings, "ha_token", None)
        self._device_state_handler: DeviceStateHandler | None = DeviceStateHandler(
            base_url=_ha_url,
            token=_ha_token,
        )

        # Response cache for repeated factual queries (US-LAT-004)
        from .response_cache import ResponseCache

        _cache_ttl = float(getattr(self._settings, "response_cache_ttl", 300.0))
        self._response_cache: ResponseCache | None = (
            ResponseCache(ttl=_cache_ttl) if _cache_ttl > 0 else None
        )

        # Only create HABridge if HA is configured
        self._ha_bridge: HABridge | None = None
        if self._settings.ha_base_url and self._settings.ha_token:
            try:
                self._ha_bridge = HABridge(user_id=self._user_id)
                logger.info("Home Assistant bridge initialized")
            except Exception as exc:
                logger.warning("Failed to initialize Home Assistant bridge: %s", exc)
                self._ha_bridge = None

        # Canonical media runtime (US-121). This initial snapshot is deliberately
        # conservative; Task 6 owns dynamic refresh and group-management surfaces.
        self._configure_media_service(music_assistant_client=_ma_client)

        # Tool result post-processing handler (US-013)
        from .tools.result_handler import ToolResultHandler

        self._result_handler = ToolResultHandler(
            tool_router_fn=self._tool_router_fn,
            ha_bridge=self._ha_bridge,
        )

        # Context builder: assembles system prompt, messages, and user facts (US-014)
        # while US-123 source policy supplies content-free cache invalidation.
        from .context.active import get_active_context_store
        from .context.builder import ContextBuilder
        from .context.source_policy import ContextSourcePolicyStore

        self._context_source_policy = ContextSourcePolicyStore()
        self._active_context_store = get_active_context_store()
        self._context_builder = ContextBuilder(
            settings=self._settings,
            history=[],
            user_id=self._user_id,
            followup_engine=self._followup_engine,
            # Live per-user view: resolves to the request user's history at
            # build time instead of a construction-time snapshot (#303).  The
            # optional argument keeps request identities out of shared state.
            history_provider=lambda user_id=None: self._history_for(
                user_id if user_id is not None else self._require_user_id()
            ),
            source_policy_store=self._context_source_policy,
            active_context_store=self._active_context_store,
            model_budget_provider=self._model_context_budget,
        )

        # Intent router: handles direct-reply shortcuts without LLM (US-015)
        from .intent.router import IntentRouter

        self._intent_router = IntentRouter(tool_context_fn=self._build_tool_context)

        # Proactive suggestion engine (US-036)
        from .suggestions.engine import SuggestionEngine
        from .suggestions.pattern_detector import PatternEntry

        _dismissed_path = getattr(self._settings, "dismissed_suggestions_path", None)
        _automations_path = getattr(self._settings, "automations_path", None)
        self._suggestion_engine: SuggestionEngine | None = SuggestionEngine(
            dismissed_path=_dismissed_path,
            automations_path=_automations_path,
            contextual_limit_for_owner=self._contextual_daily_limit_for_owner,
        )
        # In-memory command log for pattern detection (wall-clock timestamps),
        # keyed by user_id so one user's commands never seed another user's
        # suggestions (issue #303).
        self._pattern_entries: dict[str, list[PatternEntry]] = {}

        # Response builder: cache, TTS cleaning, suggestions, followups (US-017)
        from .response.builder import ResponseBuilder

        self._response_builder = ResponseBuilder(
            settings=self._settings,
            response_cache=self._response_cache,
            suggestion_engine=self._suggestion_engine,
            followup_engine=self._followup_engine,
        )

        # Action dispatcher: skill invocation, HA routing, tool dispatch, LLM, post-process (US-016)
        from .actions.dispatcher import ActionDispatcher

        self._action_dispatcher = ActionDispatcher(
            context_builder=self._context_builder,
            llm=self._llm,
            result_handler=self._result_handler,
            ha_bridge=self._ha_bridge,
            tool_dispatcher=self._tool_dispatcher,
            skill_trainer=self._skill_trainer,
            skill_registry=self._skill_registry,
            skill_router=self._skill_router,
            shopping_list_handler=self._shopping_list_handler,
            music_handler=None,
            device_state_handler=self._device_state_handler,
            suggestion_engine=self._suggestion_engine,
            pattern_entries=self._pattern_entries,
            active_context_store=self._active_context_store,
            build_tool_context_fn=self._build_tool_context,
            model_call_fn_builder=self._build_tool_model_call,
            run_plugins_fn=self._run_plugins,
        )

    def _configure_media_service(self, *, music_assistant_client: Any | None = None) -> None:
        """Configure canonical media tools with command-time discovery refresh."""
        from .audio.speaker_discovery import get_speaker_discovery
        from .identity import list_known_users
        from .media.adapters import (
            HomeAssistantMediaAdapter,
            MusicAssistantAdapter,
            SmartSpeakerAdapter,
        )
        from .media.groups import SpeakerGroupStore
        from .media.models import AudioTarget, TargetKind, TargetProviderAdapter
        from .media.registry import AudioTargetRegistry
        from .media.service import MediaService
        from .media.tools import set_media_service
        from .permissions import get_permissions

        adapters: dict[str, TargetProviderAdapter] = {}

        class CachedSpeakerDiscovery:
            def discover_now(self):
                return get_speaker_discovery().get_cached_speakers()

        smart_adapter = SmartSpeakerAdapter(CachedSpeakerDiscovery())
        adapters[smart_adapter.provider] = smart_adapter

        ha_bridge = getattr(self, "_ha_bridge", None)
        if ha_bridge is not None:
            ha_adapter = HomeAssistantMediaAdapter(ha_bridge)
            adapters[ha_adapter.provider] = ha_adapter
        if music_assistant_client is not None:
            ma_adapter = MusicAssistantAdapter(music_assistant_client)
            adapters[ma_adapter.provider] = ma_adapter

        def normalize(value: str) -> str:
            return " ".join(value.casefold().replace("_", " ").split())

        def build_registry() -> AudioTargetRegistry:
            targets: list[AudioTarget] = []
            for adapter in adapters.values():
                try:
                    targets.extend(adapter.discover_targets())
                except Exception as exc:
                    logger.warning("Failed to refresh %s media targets: %s", adapter.provider, exc)

            base_by_id = {target.id: target for target in targets}
            group_store = SpeakerGroupStore(
                target_exists=base_by_id.__contains__,
                target_capabilities=lambda target_id: base_by_id[target_id].capabilities,
            )
            try:
                groups = group_store.list()
            except (KeyError, ValueError) as exc:
                logger.warning("Failed to load canonical speaker groups: %s", exc)
                groups = ()
            for group in groups:
                members = tuple(base_by_id[member_id] for member_id in group.member_ids)
                online = bool(members) and all(member.online for member in members)
                targets.append(
                    AudioTarget(
                        id=group.id,
                        native_id=group.id,
                        provider="group",
                        kind=TargetKind.GROUP,
                        display_name=group.name,
                        aliases=(),
                        room=None,
                        capabilities=frozenset(),
                        online=online,
                        health="configured" if online else "member_unavailable",
                    )
                )

            known_users: set[str] = set()
            bound_user = getattr(self, "_user_id", None)
            if isinstance(bound_user, str):
                known_users.add(bound_user)
            try:
                known_users.update(
                    str(user["id"])
                    for user in list_known_users()
                    if isinstance(user, dict) and isinstance(user.get("id"), str)
                )
            except Exception as exc:
                logger.warning("Failed to enumerate users for media authorization: %s", exc)

            base_ids = frozenset(base_by_id)
            group_members = {group.id: frozenset(group.member_ids) for group in groups}
            authorized: dict[str, frozenset[str]] = {}
            for user_id in known_users:
                try:
                    permissions = set(get_permissions(user_id))
                except Exception as exc:
                    logger.warning("Failed to resolve media permissions for %s: %s", user_id, exc)
                    permissions = set()
                allowed_base = (
                    base_ids if permissions.intersection({"ha_control", "admin"}) else frozenset()
                )
                allowed_groups = {
                    group_id
                    for group_id, member_ids in group_members.items()
                    if member_ids and member_ids.issubset(allowed_base)
                }
                authorized[user_id] = frozenset((*allowed_base, *allowed_groups))

            origin_targets: dict[str, str] = {}
            room_map = getattr(self._settings, "device_room_map", {}) or {}
            if isinstance(room_map, dict):
                for device_id, room_name in room_map.items():
                    if not isinstance(device_id, str) or not device_id.strip():
                        continue
                    if not isinstance(room_name, str) or not room_name.strip():
                        continue
                    wanted = normalize(room_name)
                    matches = []
                    for target in base_by_id.values():
                        labels = {
                            normalize(target.display_name),
                            normalize(target.native_id.rsplit(".", 1)[-1]),
                        }
                        if target.room:
                            labels.add(normalize(target.room))
                        if wanted in labels:
                            matches.append(target)
                    if len(matches) == 1:
                        origin_targets[device_id] = matches[0].id

            registry = AudioTargetRegistry(
                targets,
                authorized_target_ids=authorized,
                origin_device_targets=origin_targets,
            )
            self._media_registry = registry
            self._speaker_group_store = group_store
            return registry

        registry = build_registry()
        service = MediaService(
            registry=registry,
            adapters=adapters,
            registry_refresher=build_registry,
        )
        self._media_service = service
        set_media_service(service)

    def _schedule_daily_prune(self) -> None:
        """Prune old history turns and schedule the next prune in 24 hours.

        Runs once immediately at startup, then repeats daily via a daemon thread.
        Safe to call if ``_history_store`` is None (no-op).
        """
        if self._history_store is None or self._user_id is None:
            return
        retention_days = int(getattr(self._settings, "history_retention_days", 30))
        try:
            deleted = self._history_store.prune(self._user_id, keep_days=retention_days)
            if deleted:
                logger.debug(
                    "Pruned %d old history turns for user %s (retention=%d days)",
                    deleted,
                    self._user_id,
                    retention_days,
                )
        except Exception as exc:
            logger.warning("History prune failed: %s", exc)
        # Schedule next prune in 24 hours (daemon so it doesn't block process exit)
        timer = threading.Timer(86400, self._schedule_daily_prune)
        timer.daemon = True
        timer.start()
        self._prune_timer = timer

    @property
    def user_id(self) -> str | None:
        """Get the bound user ID for this assistant session (None when unbound)."""
        return self._user_id

    # ------------------------------------------------------------------
    # Identity resolution (issue #303)
    # ------------------------------------------------------------------

    def _require_user_id(self) -> str:
        """Return the bound user ID, failing closed when the instance is unbound."""
        user_id: str | None = getattr(self, "_user_id", None)
        if user_id is None:
            raise IdentityRequiredError(_IDENTITY_REQUIRED_MESSAGE)
        return user_id

    def _resolve_request_user_id(self, active_user_id: str | None) -> str:
        """Resolve the validated identity a request operates as.

        The effective identity comes only from an explicit validated request
        identity or the explicit validated constructor identity.  A missing
        identity fails closed before any private state is touched; it never
        becomes ``"default"``.

        Raises:
            ValueError: If *active_user_id* fails canonical validation.
            IdentityRequiredError: If no identity is available at all.
        """
        if active_user_id is not None:
            return validate_user_id(active_user_id)
        return self._require_user_id()

    # ------------------------------------------------------------------
    # Per-user in-memory history (issue #303)
    # ------------------------------------------------------------------

    def _history_key(self, user_id: str) -> str:
        conversation_id = getattr(self, "_conversation_id", None)
        return user_id if conversation_id is None else f"{user_id}\0{conversation_id}"

    def _load_persisted_history(self, user_id: str) -> list[ConversationTurn]:
        """Load the most recent persisted turns for *user_id* (empty when no store)."""
        store = getattr(self, "_history_store", None)
        if store is None:
            return []
        try:
            conversation_id = getattr(self, "_conversation_id", None)
            if conversation_id is None:
                stored = store.load_history(user_id, limit=50)
            else:
                stored = store.load_history(
                    user_id,
                    limit=50,
                    conversation_id=conversation_id,
                )
            return [ConversationTurn(speaker=row["role"], text=row["content"]) for row in stored]
        except Exception as exc:
            logger.warning("Failed to load history for user %s: %s", user_id, exc)
            return []

    def _history_for(self, user_id: str) -> list[ConversationTurn]:
        """Return the in-memory history window for *user_id*, loading it lazily."""
        histories: dict[str, list[ConversationTurn]] = self.__dict__.setdefault("_histories", {})
        key = self._history_key(user_id)
        hist = histories.get(key)
        if hist is None:
            hist = self._load_persisted_history(user_id)
            histories[key] = hist
        return hist

    @property
    def _history(self) -> list[ConversationTurn]:
        """History window for the bound ``self._user_id`` (fails closed unbound)."""
        return self._history_for(self._require_user_id())

    @_history.setter
    def _history(self, value: list[ConversationTurn]) -> None:
        user_id = self._require_user_id()
        self.__dict__.setdefault("_histories", {})[self._history_key(user_id)] = list(value)

    # ------------------------------------------------------------------
    # Per-user pending follow-ups (issue #303)
    # ------------------------------------------------------------------

    def _pending_followups_map(self) -> dict[str, str | None]:
        """Return the per-user pending-followup map (``__new__``-fixture safe)."""
        pending: dict[str, str | None] = self.__dict__.setdefault("_pending_followups", {})
        return pending

    @property
    def _pending_followup(self) -> str | None:
        """Pending follow-up cue for the bound user (None when unbound)."""
        user_id = getattr(self, "_user_id", None)
        if user_id is None:
            return None
        return self._pending_followups_map().get(user_id)

    @_pending_followup.setter
    def _pending_followup(self, value: str | None) -> None:
        user_id = getattr(self, "_user_id", None)
        if user_id is None:
            if value is None:
                return
            raise IdentityRequiredError(_IDENTITY_REQUIRED_MESSAGE)
        self._pending_followups_map()[user_id] = value

    def _ensure_followup_session(self, user_id: str) -> None:
        """Initialize or attach *user_id*'s follow-up session exactly once.

        For a bound constructor identity this happened in ``__init__``.  For
        additional request identities (and the first identity on an unbound
        instance) the user-private cue state is only touched here, after the
        identity has been validated.
        """
        sessions: set[str] = self.__dict__.setdefault("_followup_sessions", set())
        if user_id in sessions:
            return
        sessions.add(user_id)
        engine = getattr(self, "_followup_engine", None)
        if engine is None:
            # Only genuinely unbound real constructions defer engine creation;
            # test shells built via __new__ never bootstrap implicitly.
            if not getattr(self, "_followup_bootstrap_pending", False):
                return
            from .followup_engine import init_followup_engine as _init_fe

            self._followup_bootstrap_pending = False
            engine, pending = _init_fe(self._settings, user_id)
            self._followup_engine = engine
            self._pending_followups_map()[user_id] = pending
            return
        try:
            if hasattr(engine, "start_session"):
                engine.start_session(user_id)
            pending = None
            if hasattr(engine, "get_followup_prompt"):
                pending = engine.get_followup_prompt(user_id)
            self._pending_followups_map()[user_id] = pending
        except Exception as exc:
            logger.debug("Follow-up session init failed for user: %s", exc)

    @property
    def has_pending_followup(self) -> bool:
        """Check if there's a pending follow-up for this session."""
        return self._pending_followup is not None

    @property
    def pending_followup_prompt(self) -> str | None:
        """Get the pending follow-up prompt if any."""
        return self._pending_followup

    def _get_followup_lock(self) -> asyncio.Lock:
        """Return the follow-up lock, creating it lazily when needed."""
        lock = getattr(self, "_followup_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._followup_lock = lock
        return lock

    async def _prepare_model_input(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        tool_context: str | None = None,
    ) -> tuple[str, list[dict[str, str]]]:
        if not transcript.strip():
            raise ValueError("Transcript must not be empty")

        # Fail closed before any per-user context or cue state is touched.
        user_id = self._resolve_request_user_id(active_user_id)

        ctx = self._context_builder.build(
            transcript,
            voice_mode=voice_mode,
            active_user_id=active_user_id,
            tool_context=tool_context,
        )
        prompt = ctx.prompt
        messages = ctx.messages

        async with self._get_followup_lock():
            pending = self._pending_followups_map().get(user_id)
            budget = getattr(ctx, "budget", None)
            if pending and budget is not None:
                hint_text = (
                    f'You may want to ask the user: "{pending}" as a natural conversation starter.'
                )
                extra = budget.count_tokens(hint_text) + 16
                if int(getattr(ctx, "prompt_tokens", 0)) + extra > budget.input_limit:
                    # REV-08: never push the prompt past the selected model's
                    # budget; the cue stays pending for a later turn.
                    pending = None
            if pending:
                followup_text = (
                    f'You may want to ask the user: "{pending}" '
                    "as a natural conversation starter."
                )
                followup_hint = f"\n[Note: {followup_text}]"
                prompt = prompt + followup_hint
                messages.insert(-1, {"role": "system", "content": followup_text})
                self._pending_followups_map()[user_id] = None
                engine = self._followup_engine
                if engine and hasattr(engine, "mark_current_cue_asked"):
                    try:
                        engine.mark_current_cue_asked(user_id)
                    except Exception as exc:
                        logger.debug("mark_current_cue_asked failed: %s", exc)

        return prompt, messages

    async def _prepare_prompt(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        tool_context: str | None = None,
    ) -> str:
        prompt, _messages = await self._prepare_model_input(
            transcript,
            voice_mode=voice_mode,
            active_user_id=active_user_id,
            tool_context=tool_context,
        )
        return prompt

    def _latency_provider_model(self) -> tuple[str, str]:
        """Return latency-safe provider/model identifiers without deprecated config access."""
        settings_obj = getattr(self, "_settings", None)
        llm_config = getattr(settings_obj, "llm", None)
        provider = getattr(llm_config, "llm_provider", None)
        if provider is None:
            provider = getattr(settings_obj, "llm_provider", "unknown")
        llm_obj = getattr(self, "_llm", None)
        model = getattr(llm_obj, "model_name", None) or getattr(llm_config, "model_name", None)
        if model is None:
            model = getattr(settings_obj, "llm_model", "unknown")
        return str(provider or "unknown"), str(model or "unknown")

    def _provider_attempt_latency_ms(self, started_ns: int) -> float:
        return max(0.0, (time.perf_counter_ns() - started_ns) / 1_000_000)

    def _record_provider_success(self, started_ns: int) -> None:
        router = getattr(self, "_router", None)
        if not isinstance(router, ModelRouter):
            return
        provider, _model = self._latency_provider_model()
        router.record_provider_success(
            provider, latency_ms=self._provider_attempt_latency_ms(started_ns)
        )

    def _record_provider_failure(self, exc: BaseException, started_ns: int) -> None:
        router = getattr(self, "_router", None)
        if not isinstance(router, ModelRouter):
            return
        provider, _model = self._latency_provider_model()
        router.record_provider_failure(
            provider,
            classify_provider_failure(exc),
            latency_ms=self._provider_attempt_latency_ms(started_ns),
        )

    def _generate_model_reply(self, prompt: str, messages: list[dict[str, str]]) -> str:
        started_ns = time.perf_counter_ns()
        try:
            try:
                reply = self._llm.generate(messages=messages)
            except TypeError:
                reply = self._llm.generate(prompt)
        except Exception as exc:
            self._record_provider_failure(exc, started_ns)
            raise
        self._record_provider_success(started_ns)
        return reply

    def _track_provider_stream(self, stream: Iterable[str], started_ns: int) -> Iterable[str]:
        try:
            yield from stream
        except Exception as exc:
            self._record_provider_failure(exc, started_ns)
            raise
        self._record_provider_success(started_ns)

    def _stream_model_reply(self, prompt: str, messages: list[dict[str, str]]) -> Iterable[str]:
        started_ns = time.perf_counter_ns()
        try:
            try:
                stream = self._llm.stream(messages=messages)
            except TypeError:
                stream = self._llm.stream(prompt)
        except Exception as exc:
            self._record_provider_failure(exc, started_ns)
            raise
        return self._track_provider_stream(stream, started_ns)

    async def _post_process_completion(
        self, transcript: str, completion: str, *, user_id: str | None = None
    ) -> str:
        from rex.mobile_api.action_context import (  # noqa: PLC0415
            mobile_action_context_active,
        )

        plugin_enrichments = (
            [] if mobile_action_context_active() else await self._run_plugins(transcript)
        )
        return await self._result_handler.process(
            transcript,
            completion,
            tool_context=self._build_tool_context(user_id),
            model_call_fn=self._build_tool_model_call(transcript, user_id=user_id),
            plugin_enrichments=plugin_enrichments,
        )

    def _record_completion(
        self, transcript: str, completion: str, *, user_id: str | None = None
    ) -> None:
        """Persist and remember a completed turn under its owning user.

        *user_id* overrides ``self._user_id`` so early-return paths (intent
        shortcuts, cache hits) and post-``_end_request`` recording attribute
        the turn to the identified speaker rather than the session default
        (issue #303).
        """
        uid = user_id if user_id is not None else getattr(self, "_user_id", None)
        if uid is None:
            raise IdentityRequiredError(_IDENTITY_REQUIRED_MESSAGE)
        # Never write history, transcripts, or in-memory windows under an
        # unvalidated key (issue #303).
        uid = validate_user_id(uid)
        now = datetime.now(UTC)
        history_store = getattr(self, "_history_store", None)
        if history_store is not None:
            try:
                conversation_id = getattr(self, "_conversation_id", None)
                if conversation_id is None:
                    history_store.save_turn(uid, "user", transcript, now)
                    history_store.save_turn(uid, "assistant", completion, now)
                else:
                    history_store.save_turn(
                        uid, "user", transcript, now, conversation_id=conversation_id
                    )
                    history_store.save_turn(
                        uid, "assistant", completion, now, conversation_id=conversation_id
                    )
            except Exception as exc:
                logger.warning("Failed to persist conversation turn: %s", exc)

        hist = self._history_for(uid)
        hist.append(ConversationTurn("user", transcript))
        hist.append(ConversationTurn("assistant", completion))
        self._histories[self._history_key(uid)] = [
            ConversationTurn(**item) if isinstance(item, dict) else item
            for item in trim_history(hist, limit=self._history_limit)  # type: ignore[arg-type]
        ]

        self._log_turn(transcript, completion, user_id=uid)

    def _looks_like_unverified_action_claim(self, completion: str) -> bool:
        return any(pattern.search(completion) for pattern in _UNVERIFIED_ACTION_CLAIM_PATTERNS)

    def _stream_tool_prefix_state(self, text: str) -> str:
        stripped = text.lstrip().upper()
        if not stripped:
            return "pending"
        prefix = _TOOL_REQUEST_PREFIX
        if prefix.startswith(stripped):
            return "pending"
        if stripped.startswith(prefix):
            return "pending"

        lowered = text.lstrip().lower()
        if self._looks_like_unverified_action_claim(text):
            return "pending"
        if len(lowered) < 80 and any(
            prefix.startswith(lowered) or lowered.startswith(prefix)
            for prefix in _ACTION_CLAIM_STREAM_PREFIXES
        ):
            return "pending"
        return "text"

    async def _stream_home_assistant_completion(
        self,
        transcript: str,
        *,
        loop: asyncio.AbstractEventLoop,
        latency_trace: LatencyTrace,
    ) -> str | None:
        from rex.mobile_api.action_context import (  # noqa: PLC0415
            mobile_action_context_active,
            mobile_scope_granted,
            run_in_executor_with_mobile_context,
        )

        if not (
            self._ha_bridge
            and self._ha_bridge.enabled
            and not mobile_action_context_active()
            and mobile_scope_granted("home.control")
        ):
            return None

        latency_trace.start("tool")
        try:
            return cast(
                str | None,
                await run_in_executor_with_mobile_context(
                    loop, self._ha_bridge.process_transcript, transcript
                ),
            )
        finally:
            latency_trace.end("tool")

    def _validate_model_response(
        self,
        result: ActionResult,
        *,
        turn_events: TurnEventStream,
        route: str,
    ) -> str | None:
        """Return a failure reason when a model-backed response is clearly invalid."""
        if not result.model_generated:
            return None

        from rex.response.validation import (  # noqa: PLC0415
            MODEL_FAILURE_MESSAGE,
            validate_model_output,
        )

        response = result.response
        validation = validate_model_output(response)
        if validation.valid:
            turn_events.emit(
                EventKind.RESPONSE_PROGRESS,
                {"stage": "output_validation", "status": "passed"},
            )
            return None

        provider, model = self._latency_provider_model()
        reason = validation.reason or "invalid_output"
        logger.warning(
            "model_output_validation_failed provider=%s model=%s route=%s output_length=%d reason=%s",
            provider,
            model,
            route,
            len(response),
            reason,
        )
        result.response = MODEL_FAILURE_MESSAGE
        turn_events.emit(
            EventKind.RESPONSE_PROGRESS,
            {
                "stage": "output_validation",
                "status": "model_failure",
                "reason": reason,
            },
        )
        return reason

    async def _deliver_safe_response(
        self,
        text: str,
        *,
        turn_events: TurnEventStream,
        response_sink: Callable[[str], Awaitable[None]] | None,
        latency_trace: LatencyTrace,
        stream_started_ns: int | None,
    ) -> None:
        """Deliver only post-validation text as ordered sentence chunks."""
        if response_sink is None:
            return
        from rex.runtime.cancellation import (  # noqa: PLC0415
            await_with_cancellation,
            current_turn_cancellation,
        )
        from rex.voice.transcripts import _split_into_sentences  # noqa: PLC0415

        cancellation = current_turn_cancellation()
        chunks = _split_into_sentences(text)
        if not chunks and text.strip():
            chunks = [text.strip()]
        for index, chunk in enumerate(chunks):
            if cancellation is not None:
                cancellation.raise_if_cancelled()
            if index == 0 and stream_started_ns is not None:
                latency_trace.add_duration_ms(
                    "first_token",
                    (time.perf_counter_ns() - stream_started_ns) / 1_000_000,
                )
            turn_events.emit(
                EventKind.RESPONSE_PROGRESS,
                {"stage": "delta", "index": index, "kind": "sentence"},
            )
            await await_with_cancellation(response_sink(chunk))

    def _compose_event_observer(self, explicit: EventObserver | None) -> EventObserver | None:
        """Combine per-call and legacy observers without shared request state."""
        legacy = getattr(self, "_turn_event_observer", None)
        if explicit is None:
            return legacy
        if legacy is None or explicit == legacy:
            return explicit

        def observe(event) -> None:  # noqa: ANN001
            legacy(event)
            explicit(event)

        return observe

    async def stream_reply(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        event_observer: EventObserver | None = None,
    ) -> AsyncIterator[str]:
        """Stream verified response sentences from the canonical TurnEngine path."""
        effective_user_id = self._resolve_request_user_id(active_user_id)
        turn_context = self._build_turn_context(effective_user_id, voice_mode=voice_mode)
        latency_provider, latency_model = self._latency_provider_model()
        latency_trace = LatencyTrace(
            channel="voice" if voice_mode else "chat",
            provider=latency_provider,
            model=latency_model,
            settings_id="voice_stream" if voice_mode else "text_stream",
        )
        stream_started_ns = time.perf_counter_ns()
        queue: asyncio.Queue[object] = asyncio.Queue()
        sentinel = object()
        legacy_observer = getattr(self, "_turn_event_observer", None)
        queued_observer = (
            event_observer
            if event_observer is not None and event_observer != legacy_observer
            else None
        )

        def stream_observer(event: TurnEvent) -> None:
            if legacy_observer is not None:
                legacy_observer(event)
            if queued_observer is not None:
                queue.put_nowait(("event", event))

        observer = (
            stream_observer if legacy_observer is not None or queued_observer is not None else None
        )

        async def response_sink(chunk: str) -> None:
            await queue.put(("chunk", chunk))

        async def run_turn() -> None:
            try:
                await self._get_or_create_turn_engine().execute_async(
                    turn_context,
                    lambda turn_events: self._run_reply_turn(
                        turn_events,
                        turn_context=turn_context,
                        transcript=transcript,
                        voice_mode=voice_mode,
                        active_user_id=active_user_id,
                        effective_user_id=effective_user_id,
                        latency_trace=latency_trace,
                        latency_event="chat_stream_latency",
                        response_sink=response_sink,
                        stream_started_ns=stream_started_ns,
                    ),
                    on_event=observer,
                )
            except BaseException as exc:
                await queue.put(("error", exc))
            finally:
                await queue.put(sentinel)

        task = asyncio.create_task(run_turn())
        try:
            while True:
                item = await queue.get()
                if item is sentinel:
                    break
                kind, payload = cast(tuple[str, object], item)
                if kind == "event":
                    if queued_observer is not None:
                        queued_observer(cast(TurnEvent, payload))
                    continue
                if kind == "error":
                    raise cast(BaseException, payload)
                yield str(payload)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _get_or_create_turn_engine(self) -> TurnEngine:
        """Return the canonical turn engine, creating it for legacy test shells."""
        engine = getattr(self, "_turn_engine", None)
        if engine is None:
            engine = TurnEngine()
            self._turn_engine = engine
        return engine

    def create_owner_agent_monitors(self, scheduler: Scheduler) -> OwnerAgentMonitors[str]:
        """Bind the resident Core Assistant to the private scheduled-monitor adapter."""
        from rex.agents.run import AgentRunStore
        from rex.agents.store import AgentDefinitionStore
        from rex.proactivity.scheduled_monitor import OwnerAgentMonitors
        from rex.proactivity.unattended import UnattendedAuthority

        definitions = AgentDefinitionStore()
        authority = UnattendedAuthority()
        runs = AgentRunStore()

        runtime = self._create_text_agent_runtime(
            definitions,
            runs,
            "Run the scheduled read-only check defined in your instructions.",
            unattended_authority=authority,
        )
        return OwnerAgentMonitors(scheduler, runtime, definitions, authority, inbox_runs=runs)

    async def invoke_desktop_agent(
        self,
        context: TurnContext,
        *,
        agent_id: str,
        workspace_scope: str,
        transcript: str,
        is_current_visit: Callable[[], bool],
    ) -> tuple[AgentRun, str]:
        """Serve a trusted desktop adapter with a visit-bound local text turn."""
        from rex.agents.run import AgentRunStore
        from rex.agents.store import AgentDefinitionStore

        if not callable(is_current_visit):
            raise PermissionError("a current authenticated desktop visit is required")
        if not isinstance(transcript, str) or len(transcript) > 4096 or not transcript.strip():
            raise ValueError("agent text must be between 1 and 4096 characters")
        runs = AgentRunStore()
        try:
            runtime = self._create_text_agent_runtime(
                AgentDefinitionStore(), runs, transcript, enable_desktop_clock=True
            )
            return await runtime.invoke(
                agent_id,
                context,
                workspace_scope=workspace_scope,
                is_current_desktop_visit=is_current_visit,
            )
        finally:
            runs.close()

    def run_reviewed_desktop_plan(
        self,
        context: TurnContext,
        *,
        objective: str,
        confirm: Callable[[str], object],
        is_current_visit: Callable[[], bool],
    ) -> str:
        """Run the default-off typed plan pilot for the resident desktop channel."""
        from rex.actions.desktop_plan import run_core_desktop_plan

        return run_core_desktop_plan(
            context,
            objective=objective,
            settings=self._settings,
            confirm=confirm,
            is_current_visit=is_current_visit,
        )

    def review_desktop_agent_motion(
        self,
        owner: str,
        agent_id: str,
        workspace_scope: str,
        is_current: Callable[[], bool],
        *,
        binding: DeviceBinding | None = None,
        expected_workspace_revision: str | None = None,
    ) -> tuple[str, str]:
        """Bind the motion review to the current agent definition and workspace grant."""
        from rex.agents.lifecycle import AgentLifecycle
        from rex.agents.store import AgentDefinitionStore, definition_revision
        from rex.mobile_api.db import default_users_db_path
        from rex.mobile_api.device_capabilities import SCOPE, has_current_motion_grant
        from rex.permissions import read_agent_workspace_grant_revision

        if not is_current():
            raise PermissionError("Agent workspace access is unavailable")
        workspace_revision = read_agent_workspace_grant_revision(owner, workspace_scope)
        if workspace_revision is None or (
            expected_workspace_revision is not None
            and workspace_revision != expected_workspace_revision
        ):
            raise PermissionError("Agent workspace access is unavailable")

        def require_access() -> None:
            if (
                not is_current()
                or read_agent_workspace_grant_revision(owner, workspace_scope) != workspace_revision
                or not is_current()
            ):
                raise PermissionError("Agent workspace access is unavailable")

        require_access()
        definition = AgentDefinitionStore().get(
            owner, agent_id, actor_user_id=owner, require_current_access=require_access
        )
        if (
            definition is None
            or definition.workspace_scope != workspace_scope
            or definition.lifecycle_status is not AgentLifecycle.ACTIVE
        ):
            raise PermissionError("Agent is unavailable")
        rules = [
            rule for rule in definition.capability_bindings if rule.get("capability_id") == SCOPE
        ]
        if not rules or any(
            rule.get("effect") != "allow" or rule.get("requires_approval", False) for rule in rules
        ):
            raise PermissionError("The agent does not allow phone motion requests")
        if binding is not None and (
            binding.user_id != owner
            or not has_current_motion_grant(default_users_db_path(), binding)
        ):
            raise PermissionError("The reviewed iPhone is unavailable")
        require_access()
        return definition_revision(definition), workspace_revision

    async def invoke_reviewed_desktop_motion(
        self,
        context: TurnContext,
        *,
        agent_id: str,
        workspace_scope: str,
        binding: DeviceBinding,
        reviewed_revision: str,
        reviewed_workspace_revision: str,
        is_current_visit: Callable[[], bool],
    ) -> tuple[AgentRun, str]:
        from rex.agents.invocation import current_agent_invocation
        from rex.agents.run import AgentRunStore
        from rex.agents.runtime import AgentRuntime
        from rex.agents.store import AgentDefinitionStore, definition_revision
        from rex.mobile_api.db import default_users_db_path
        from rex.mobile_api.device_capabilities import (
            SCOPE,
            create_agent_request,
            has_current_motion_grant,
            take_agent_result,
        )
        from rex.permissions import get_permissions, read_agent_workspace_grant_revision
        from rex.tools.registry import get_default_registry

        db = default_users_db_path()

        def require_reviewed_access() -> None:
            if (
                context.user_id != binding.user_id
                or not is_current_visit()
                or read_agent_workspace_grant_revision(binding.user_id, workspace_scope)
                != reviewed_workspace_revision
                or not is_current_visit()
                or not has_current_motion_grant(db, binding)
            ):
                raise PermissionError("The phone motion review is no longer current")

        await foreground_to_thread(require_reviewed_access)

        def permissions(owner: str) -> frozenset[str]:
            granted = set(get_permissions(owner)) - {SCOPE}
            if (
                owner == binding.user_id
                and is_current_visit()
                and has_current_motion_grant(db, binding)
            ):
                granted.add(SCOPE)
            return frozenset(granted)

        async def read_motion(
            events: TurnEventStream, definition: AgentDefinition, _authorize: AgentAuthorizer
        ) -> str:
            agent = current_agent_invocation()
            if agent is None or definition_revision(definition) != reviewed_revision:
                raise PermissionError("The reviewed agent changed")
            request = await foreground_to_thread(
                create_agent_request,
                db,
                binding,
                capability_id="sensor.gyroscope",
                purpose="Read one gyroscope sample for the reviewed desktop request",
                duration_seconds=5,
            )
            events.emit(EventKind.ACTION_PROGRESS, {"stage": "phone_motion", "status": "waiting"})
            while agent.remaining_seconds() > 1:
                result = await foreground_to_thread(take_agent_result, db, binding, request)
                if result is not None:
                    if result.status == "ok":
                        sample = result.value["samples"][0]
                        return f"Gyroscope reading (rad/s): x {sample['x']}, y {sample['y']}, z {sample['z']}."
                    if result.status == "denied":
                        return "The iPhone declined the motion request."
                    return "The iPhone did not provide a motion reading."
                await asyncio.sleep(0.5)
            return "No motion reading arrived before the request ended."

        runs = AgentRunStore()
        try:
            runtime = AgentRuntime(
                definitions=AgentDefinitionStore(),
                runs=runs,
                engine=self._get_or_create_turn_engine(),
                registry=get_default_registry().capability_registry,
                read_permissions=permissions,
                pipeline=read_motion,
            )
            return await runtime.invoke(
                agent_id,
                context,
                workspace_scope=workspace_scope,
                is_current_desktop_visit=is_current_visit,
                expected_workspace_revision=reviewed_workspace_revision,
            )
        finally:
            runs.close()

    def inspect_agent_draft_model(
        self,
        *,
        owner: str,
        agent_id: str,
        workspace_scope: str,
        revision: str,
        is_current_visit: Callable[[], bool],
    ) -> str:
        """Observe an exact draft's model or an approved or paused agent's readiness."""
        from rex.agents.lifecycle import AgentLifecycle
        from rex.agents.policy import (
            allows_agent_route,
            configured_agent_route,
            inspect_model_policy,
        )
        from rex.agents.store import (
            AgentDefinitionStore,
            AgentDraftConflictError,
            definition_revision,
        )
        from rex.permissions import read_agent_workspace_grant_revision

        workspace_revision = (
            read_agent_workspace_grant_revision(owner, workspace_scope)
            if is_current_visit()
            else None
        )

        def authorized() -> bool:
            return (
                workspace_revision is not None
                and is_current_visit()
                and read_agent_workspace_grant_revision(owner, workspace_scope)
                == workspace_revision
                and is_current_visit()
            )

        def require_access() -> None:
            if not authorized():
                raise PermissionError("agent draft workspace access is unavailable")

        require_access()
        definitions = AgentDefinitionStore()
        draft = definitions.get(
            owner, agent_id, actor_user_id=owner, require_current_access=require_access
        )
        require_access()
        if (
            draft is None
            or draft.workspace_scope != workspace_scope
            or draft.lifecycle_status
            not in {AgentLifecycle.DRAFT, AgentLifecycle.APPROVED, AgentLifecycle.PAUSED}
            or definition_revision(draft) != revision
        ):
            return "draft_conflict"

        def require_current_observation() -> bool:
            definitions.require_current_definition(draft, actor_user_id=owner, authorize=authorized)
            return True

        state = "route_unavailable"
        try:
            if draft.lifecycle_status in {AgentLifecycle.APPROVED, AgentLifecycle.PAUSED}:
                if self._ready_agent_procedures(draft, require_current_observation) is not None:
                    state = "ready"
            elif inspect_model_policy(draft) == "local_policy":
                model = self._llm
                route = ModelRouter.select_agent_local(
                    model.provider,
                    model.active_model_name(),
                    routing_mode=self._settings.llm_routing_mode,
                )
                if (
                    allows_agent_route(draft, route)
                    and require_current_observation()
                    and configured_agent_route(fresh=True) == route
                    and require_current_observation()
                ):
                    observed = model.agent_model_resident_state()
                    if (
                        require_current_observation()
                        and configured_agent_route(fresh=True) == route
                    ):
                        state = observed
            require_current_observation()
        except AgentDraftConflictError:
            return "draft_conflict"
        return state

    def _ready_agent_procedures(
        self, definition: AgentDefinition, authorized: Callable[[], bool]
    ) -> tuple[ProcedureRecord, ...] | None:
        from rex.agents.policy import (
            allows_agent_route,
            configured_agent_route,
            resolve_agent_references,
        )
        from rex.tools.registry import get_default_registry

        if not authorized():
            return None
        registry = get_default_registry().capability_registry
        procedures = resolve_agent_references(definition, registry, can_read=authorized)
        if procedures is None or not authorized():
            return None
        configured = configured_agent_route(fresh=True)
        if not authorized() or not allows_agent_route(definition, configured):
            return None
        model = self._llm
        resident = ModelRouter.select_agent_local(
            model.provider,
            model.active_model_name(),
            routing_mode=self._settings.llm_routing_mode,
        )
        if (
            (configured.provider, configured.model) != (resident.provider, resident.model)
            or not authorized()
            or model.agent_model_resident_state() != "ready"
        ):
            return None
        if not authorized():
            return None
        # The readiness probe can finish after Settings selects a different model.
        current_route = configured_agent_route(fresh=True)
        if (current_route.provider, current_route.model) != (resident.provider, resident.model):
            return None
        current = resolve_agent_references(definition, registry, can_read=authorized)
        if current != procedures or not authorized():
            return None
        # A model selection can also change while the private references are refreshed.
        if configured_agent_route(fresh=True) != current_route or not authorized():
            return None
        return procedures

    def activate_confirmed_agent_draft(
        self,
        *,
        owner: str,
        agent_id: str,
        workspace_scope: str,
        confirmed_activation: str,
        is_current_visit: Callable[[], bool],
    ) -> str:
        """Persist a confirmed activation or resumption at resident Core's commit boundary."""
        from uuid import uuid4

        from rex.agents.lifecycle import AgentLifecycle
        from rex.agents.policy import resolve_skill_references
        from rex.agents.store import (
            AgentDefinitionStore,
            AgentDraftConflictError,
            AgentDraftValidationError,
            activation_review_digest,
            definition_revision,
        )
        from rex.audit import AuditLogger, LogEntry
        from rex.permissions import read_agent_workspace_grant_revision
        from rex.runtime_paths import user_data_dir

        workspace_revision = (
            read_agent_workspace_grant_revision(owner, workspace_scope)
            if is_current_visit() is True
            else None
        )

        def authorized() -> bool:
            return (
                workspace_revision is not None
                and is_current_visit() is True
                and read_agent_workspace_grant_revision(owner, workspace_scope)
                == workspace_revision
                and is_current_visit() is True
            )

        def require_access() -> None:
            if not authorized():
                raise PermissionError("agent draft workspace access is unavailable")

        require_access()
        definitions = AgentDefinitionStore()
        draft = definitions.get(
            owner, agent_id, actor_user_id=owner, require_current_access=require_access
        )
        require_access()
        if (
            draft is None
            or draft.workspace_scope != workspace_scope
            or draft.lifecycle_status not in {AgentLifecycle.APPROVED, AgentLifecycle.PAUSED}
        ):
            return "draft_conflict"
        assert workspace_revision is not None
        revision = definition_revision(draft)

        def ready_to_activate(checked: AgentDefinition) -> bool:
            procedures = self._ready_agent_procedures(checked, authorized)
            if procedures is None:
                return False
            if confirmed_activation != activation_review_digest(
                revision, workspace_revision, procedures
            ):
                raise AgentDraftConflictError("agent activation references changed")
            return True

        try:
            reviewed_procedures: tuple[ProcedureRecord, ...] = ()
            if draft.skill_refs:

                def require_current_review() -> bool:
                    definitions.require_current_definition(
                        draft, actor_user_id=owner, authorize=authorized
                    )
                    return True

                status, reviewed_procedures = resolve_skill_references(
                    draft, None, can_read=require_current_review
                )
                require_current_review()
                if status != "resolved":
                    return "activation_blocked"
            if (
                activation_review_digest(revision, workspace_revision, reviewed_procedures)
                != confirmed_activation
            ):
                return "draft_conflict"
            saved = definitions.activate_confirmed_definition(
                draft,
                actor_user_id=owner,
                confirmed_revision=revision,
                authorize=authorized,
                ready_to_activate=ready_to_activate,
                reviewed_procedures=reviewed_procedures,
            )
        except AgentDraftConflictError:
            return "draft_conflict"
        except AgentDraftValidationError:
            return "activation_blocked" if authorized() else "draft_conflict"
        try:
            AuditLogger(log_dir=user_data_dir(owner) / "logs").log(
                LogEntry(
                    action_id=uuid4().hex,
                    tool="agent_draft_activation",
                    policy_decision="allowed",
                    tool_result={
                        "outcome": (
                            "resumed"
                            if draft.lifecycle_status is AgentLifecycle.PAUSED
                            else "activated"
                        )
                    },
                )
            )
        except (OSError, ValueError):
            logger.warning("Could not record agent draft activation")
        if not authorized():
            raise PermissionError("agent draft workspace access is unavailable")
        try:
            definitions.require_current_definition(saved, actor_user_id=owner, authorize=authorized)
        except AgentDraftConflictError:
            return "draft_conflict"
        return "activated"

    def _create_text_agent_runtime(
        self,
        definitions: AgentDefinitionStore,
        runs: AgentRunStore,
        transcript: str,
        *,
        unattended_authority: UnattendedAuthority | None = None,
        enable_desktop_clock: bool = False,
    ) -> AgentRuntime[str]:
        from rex.agents.runtime import AgentRuntime
        from rex.permissions import get_permissions
        from rex.tools.registry import get_default_registry

        tools = get_default_registry()
        text = transcript.strip()
        plan_request = _DESKTOP_AGENT_PLAN.match(text) if enable_desktop_clock else None
        clock_text = text[plan_request.end() :].strip() if plan_request else text
        clock_request = _DESKTOP_AGENT_CLOCK.fullmatch(clock_text) if enable_desktop_clock else None
        clock_location = (clock_request.group(1) or "UTC") if clock_request else None

        async def generate(
            events: TurnEventStream, _definition: AgentDefinition, _authorize: AgentAuthorizer
        ) -> str:
            if plan_request:
                if clock_location is None:
                    return "This agent only supports clock plans. Try /plan current time in UTC."
                return await self._read_desktop_agent_clock_plan(events, tools, clock_location)
            if clock_location is not None:
                return await self._read_desktop_agent_clock(events, clock_location)
            return await self.run_local_agent_text(events, transcript)

        return AgentRuntime(
            definitions=definitions,
            runs=runs,
            engine=self._get_or_create_turn_engine(),
            registry=tools.capability_registry,
            read_permissions=lambda owner: frozenset(get_permissions(owner)),
            tools=tools if clock_location is not None else None,
            unattended_authority=unattended_authority,
            pipeline=generate,
        )

    async def _read_desktop_agent_clock_plan(
        self, events: TurnEventStream, tools: ToolRegistry, location: str
    ) -> str:
        from rex.actions.typed_plan import PlanOutcome
        from rex.actions.typed_plan_service import PlanRunStatus, run_admitted_clock_plan

        run = await foreground_to_thread(
            run_admitted_clock_plan,
            location,
            settings=self._settings,
            registry=tools,
            dispatcher=self._tool_dispatcher,
        )
        result = run.result
        status = result.outcome if result is not None else run.status
        events.emit(EventKind.ACTION_PROGRESS, {"stage": "agent_clock_plan", "status": status})
        if run.status is PlanRunStatus.DISABLED:
            return "Typed plans are turned off."
        if result is not None and result.outcome is PlanOutcome.COMPLETED:
            record = result.graph_result.records[f"{result.plan_id}:clock"]
            reading = record.tool_result
            if reading is not None and isinstance(reading.output, dict):
                timestamp = reading.output.get("local_time")
                timezone = reading.output.get("timezone")
                if isinstance(timestamp, str) and isinstance(timezone, str):
                    return f"Clock plan completed. {timestamp} ({timezone})."
        return "The clock plan could not read the time."

    async def _read_desktop_agent_clock(self, events: TurnEventStream, location: str) -> str:
        from rex.agents.invocation import current_agent_invocation

        agent = current_agent_invocation()
        if agent is None or agent.turn is not events.context:
            raise PermissionError("an admitted agent turn is required")
        agent.check_current()
        context = {"user_id": agent.turn.user_id}
        result = await foreground_to_thread(
            self._tool_dispatcher.dispatch, "time_now", {"location": location}, context
        )
        agent.check_current()
        events.emit(EventKind.ACTION_PROGRESS, {"stage": "agent_clock", "status": result.status})
        if result.status in {"denied", "unavailable", "confirmation_required"}:
            return "Clock access is unavailable for this agent."
        if result.success and isinstance(result.output, dict):
            timestamp = result.output.get("local_time")
            timezone = result.output.get("timezone")
            if isinstance(timestamp, str) and isinstance(timezone, str):
                return f"{timestamp} ({timezone})."
        return "I couldn't read the clock for that location."

    def _build_turn_context(self, effective_user_id: str, *, voice_mode: bool) -> TurnContext:
        """Create a turn context without widening existing runtime authority."""
        invocation = current_turn_invocation()
        return TurnContext.create(
            user_id=effective_user_id,
            scope=TurnScope.USER,
            source=invocation.source,
            device_id=invocation.device_id,
            response_mode=ResponseMode.VOICE if voice_mode else ResponseMode.SCREEN,
            authorization=AuthorizationSnapshotRef(
                policy_ref="rex-policy:existing-runtime",
                permission_ref=f"rex-permissions:validated-user:{effective_user_id}",
            ),
        )

    def _prepare_model_route(
        self,
        transcript: str,
        *,
        latency_trace: LatencyTrace,
        turn_events: TurnEventStream,
    ) -> tuple[Callable[[], None] | None, ModelRouteDecision | None]:
        """Apply and publish the request-scoped model route."""
        route_cleanup, route_decision = self._begin_request(transcript)
        if route_decision is not None and route_decision.model:
            latency_trace.model = route_decision.model
        else:
            latency_trace.model = str(getattr(self._llm, "model_name", None) or latency_trace.model)
        latency_trace.end("routing")
        route_details: dict[str, object] = {
            "stage": "model_router",
            "model": latency_trace.model,
        }
        if route_decision is not None:
            route_details.update(route_decision.to_metadata())
        turn_events.emit(EventKind.ROUTE_PROGRESS, route_details)
        return route_cleanup, route_decision

    def _context_cache_request(self, turn_context: TurnContext) -> ContextCacheRequest:
        """Build cache identity from the active request-scoped provider/model."""
        provider = getattr(self._llm, "provider", None)
        if not isinstance(provider, str) or not provider.strip():
            provider = str(getattr(self._settings, "llm_provider", None) or "unknown")
        active_model = getattr(self._llm, "active_model_name", None)
        model_name = active_model() if callable(active_model) else None
        if not isinstance(model_name, str) or not model_name.strip():
            model_name = getattr(self._llm, "model_name", None)
        if not isinstance(model_name, str) or not model_name.strip():
            model_name = str(getattr(self._settings, "llm_model", None) or "unknown")
        return ContextCacheRequest(
            user_id=turn_context.user_id if turn_context.scope is TurnScope.USER else None,
            scope=turn_context.scope,
            authorization=turn_context.authorization,
            model_provider=provider,
            model_name=model_name,
        )

    async def run_local_agent_text(self, turn_events: TurnEventStream, transcript: str) -> str:
        """Generate text inside an admitted agent turn using the resident local model."""
        from rex.agents.invocation import current_agent_invocation
        from rex.response.builder import ResponseBuilder
        from rex.response.conversational import classify_non_factual_request

        agent = current_agent_invocation()
        if agent is None or agent.turn is not turn_events.context:
            raise PermissionError("an admitted agent turn is required")
        agent.check_current()
        if not transcript.strip():
            raise ValueError("agent text must not be empty")
        model = self._llm
        route = ModelRouter.select_agent_local(
            model.provider, model.active_model_name(), routing_mode=self._settings.llm_routing_mode
        )
        if not route.provider:
            raise PermissionError("the local agent model route is unavailable")
        agent.require_model(route.provider, route.model)
        turn_events.emit(EventKind.ROUTE_PROGRESS, {"stage": route.evidence[0]})
        context = self._get_or_create_context_builder().build(
            transcript, active_user_id=agent.turn.user_id
        )
        turn_events.emit(EventKind.CONTEXT_PROGRESS, {"stage": "isolated_agent_context"})
        answer = await foreground_to_thread(model.generate, prompt=context.prompt)
        agent.check_current()
        result = ActionResult(
            success=True,
            response=answer,
            model_generated=True,
            model_response_kind=classify_non_factual_request(transcript),
        )
        if self._validate_model_response(result, turn_events=turn_events, route="local_agent"):
            raise RuntimeError("the local agent model returned an invalid response")
        response = ResponseBuilder().build(result, context, user_id=agent.turn.user_id)
        agent.check_current()
        turn_events.emit(
            EventKind.RESPONSE_PROGRESS,
            {
                "stage": "response_builder",
                "status": "evidence_unavailable" if response.evidence_errors else "completed",
            },
        )
        return response.text

    async def _run_reply_turn(
        self,
        turn_events: TurnEventStream,
        *,
        turn_context: TurnContext,
        transcript: str,
        voice_mode: bool,
        active_user_id: str | None,
        effective_user_id: str,
        latency_trace: LatencyTrace,
        latency_event: str,
        response_sink: Callable[[str], Awaitable[None]] | None = None,
        stream_started_ns: int | None = None,
    ) -> str:
        """Run the shared verified reply pipeline for text and streaming delivery."""
        from rex.agents.invocation import current_agent_invocation

        if current_agent_invocation() is not None:
            raise PermissionError("agent reply pipeline is unavailable")
        loop = asyncio.get_running_loop()
        check_cancelled = turn_context.cancellation.raise_if_cancelled
        check_cancelled()
        self._ensure_followup_session(effective_user_id)
        latency_trace.start("routing")

        # C8: any new turn retires the previous held remainder for this owner and
        # origin; only an immediate "tell me more" may receive it.
        two_depth_key = self._two_depth_key(turn_context, voice_mode, response_sink)
        if two_depth_key is not None:
            from rex.response.two_depth import continuation_store, is_tell_me_more

            remainder = continuation_store().take(two_depth_key)
            if remainder is not None and is_tell_me_more(transcript):
                latency_trace.end("routing")
                latency_trace.start("completion")
                check_cancelled()
                self._record_completion(transcript, remainder, user_id=effective_user_id)
                turn_events.emit(
                    EventKind.RESPONSE_PROGRESS,
                    {"stage": "completed", "source": "continuation", "history_recorded": True},
                )
                await self._deliver_safe_response(
                    remainder,
                    turn_events=turn_events,
                    response_sink=response_sink,
                    latency_trace=latency_trace,
                    stream_started_ns=stream_started_ns,
                )
                latency_trace.end("completion")
                latency_trace.finish()
                latency_trace.log_summary(logger, event=latency_event)
                return remainder

        transcript = self._apply_spoken_lexicon(
            transcript, effective_user_id, voice_mode=voice_mode, turn_events=turn_events
        )
        check_cancelled()

        intent = self._get_or_create_intent_router().route(
            transcript,
            settings=self._settings,
            suggestion_engine=getattr(self, "_suggestion_engine", None),
            user_id=effective_user_id,
        )
        check_cancelled()
        turn_events.emit(
            EventKind.ROUTE_PROGRESS,
            {
                "stage": "intent",
                "handled": bool(intent.handled),
                "intent_type": intent.intent_type or "unknown",
            },
        )
        if intent.handled and not (intent.intent_type == "greeting" and active_user_id is not None):
            latency_trace.end("routing")
            latency_trace.start("completion")
            completion = cast(str, intent.response)
            check_cancelled()
            self._record_completion(transcript, completion, user_id=effective_user_id)
            turn_events.emit(
                EventKind.RESPONSE_PROGRESS,
                {"stage": "completed", "source": "intent", "history_recorded": True},
            )
            await self._deliver_safe_response(
                completion,
                turn_events=turn_events,
                response_sink=response_sink,
                latency_trace=latency_trace,
                stream_started_ns=stream_started_ns,
            )
            latency_trace.end("completion")
            latency_trace.finish()
            latency_trace.log_summary(logger, event=latency_event)
            return self._spoken_two_depth(two_depth_key, completion, check_cancelled)

        check_cancelled()
        cached = None
        if self._should_check_response_cache(intent):
            cached = self._get_or_create_response_builder().check_cache(
                transcript, user_id=effective_user_id
            )
        check_cancelled()
        turn_events.emit(
            EventKind.ROUTE_PROGRESS,
            {"stage": "cache", "cache_hit": cached is not None},
        )
        if cached is not None:
            latency_trace.end("routing")
            latency_trace.start("completion")
            completion = cast(str, cached)
            check_cancelled()
            self._record_completion(transcript, completion, user_id=effective_user_id)
            turn_events.emit(
                EventKind.RESPONSE_PROGRESS,
                {"stage": "completed", "source": "cache", "history_recorded": True},
            )
            await self._deliver_safe_response(
                completion,
                turn_events=turn_events,
                response_sink=response_sink,
                latency_trace=latency_trace,
                stream_started_ns=stream_started_ns,
            )
            latency_trace.end("completion")
            latency_trace.finish()
            latency_trace.log_summary(logger, event=latency_event)
            return self._spoken_two_depth(two_depth_key, completion, check_cancelled)

        check_cancelled()
        route_cleanup, _route_decision = self._prepare_model_route(
            transcript,
            latency_trace=latency_trace,
            turn_events=turn_events,
        )
        model_failure_reason: str | None = None
        try:
            check_cancelled()
            cache_request = self._context_cache_request(turn_context)
            context = self._get_or_create_context_builder().build(
                transcript,
                voice_mode=voice_mode,
                active_user_id=active_user_id,
                cache_request=cache_request,
            )
            check_cancelled()
            turn_events.emit(
                EventKind.CONTEXT_PROGRESS,
                {"stage": "built", "scope": turn_context.scope.value},
            )
            result = await self._get_or_create_action_dispatcher().dispatch(
                intent,
                context,
                transcript,
                voice_mode=voice_mode,
                active_user_id=active_user_id,
                user_id=effective_user_id,
                loop=loop,
                latency_trace=latency_trace,
                turn_events=turn_events,
            )
            check_cancelled()
            model_failure_reason = self._validate_model_response(
                result,
                turn_events=turn_events,
                route=intent.intent_type or "action_dispatch",
            )
            latency_trace.start("completion")
            if model_failure_reason is None:
                self._prepare_contextual_suggestion(
                    effective_user_id,
                    response_text=str(result.response),
                )
                final = self._get_or_create_response_builder().build(
                    result, context, transcript=transcript, user_id=effective_user_id
                )
                check_cancelled()
                completion = final.text
                turn_events.emit(
                    EventKind.RESPONSE_PROGRESS,
                    {"stage": "response_builder", "status": "completed"},
                )
            else:
                completion = str(result.response)
        except ContextBudgetExceeded as exc:
            # REV-08: mandatory content cannot fit the selected model. Nothing
            # was truncated and no model ran; tell the user plainly.
            completion = str(exc)
            model_failure_reason = "context_too_large"
            latency_trace.start("completion")
        except Exception:
            latency_trace.finish()
            latency_trace.log_summary(logger, event=latency_event)
            raise
        finally:
            self._end_request(route_cleanup)

        check_cancelled()
        self._record_completion(transcript, completion, user_id=effective_user_id)
        check_cancelled()
        turn_events.emit(
            EventKind.RESPONSE_PROGRESS,
            {"stage": "history", "history_recorded": True},
        )
        await self._deliver_safe_response(
            completion,
            turn_events=turn_events,
            response_sink=response_sink,
            latency_trace=latency_trace,
            stream_started_ns=stream_started_ns,
        )
        if model_failure_reason is not None:
            turn_events.finish(
                EventKind.FAILED,
                {
                    "failure_kind": "model_failure",
                    "reason": model_failure_reason,
                },
            )
        latency_trace.end("completion")
        latency_trace.finish()
        latency_trace.log_summary(logger, event=latency_event)
        if model_failure_reason is not None:
            return completion
        return self._spoken_two_depth(two_depth_key, completion, check_cancelled)

    @staticmethod
    def _spoken_two_depth(
        key: tuple[str, str, str] | None,
        completion: str,
        check_cancelled: Callable[[], None],
    ) -> str:
        """C8: speak a verbatim summary of the delivered verified text and hold the rest.

        Intent shortcut, cached and model replies all reach here only after history
        recorded and delivery released the same full text.
        """
        if key is None:
            return completion
        from rex.response.two_depth import continuation_store, render_two_depth

        rendering = render_two_depth(completion)
        if rendering.remainder is None:
            return completion
        check_cancelled()
        continuation_store().put(key, rendering.remainder)
        return rendering.spoken

    def _apply_spoken_lexicon(
        self,
        transcript: str,
        user_id: str,
        *,
        voice_mode: bool,
        turn_events: TurnEventStream,
    ) -> str:
        """C6: correct safe, unambiguous misheard owner terms in a spoken turn."""
        if not voice_mode or getattr(self._settings, "phonetic_lexicon_enabled", False) is not True:
            return transcript
        from rex.voice.lexicon import LexiconError, SpokenLexiconStore, apply_lexicon

        try:
            entries = SpokenLexiconStore().list_entries(user_id)
        except LexiconError:
            turn_events.emit(
                EventKind.ROUTE_PROGRESS, {"stage": "lexicon", "status": "unavailable"}
            )
            return transcript
        if not entries:
            return transcript
        result = apply_lexicon(transcript, entries)
        turn_events.emit(
            EventKind.ROUTE_PROGRESS,
            {"stage": "lexicon", "applied": result.applied, "suggested": result.suggested},
        )
        return result.text

    def _two_depth_key(
        self,
        turn_context: TurnContext,
        voice_mode: bool,
        response_sink: Callable[[str], Awaitable[None]] | None,
    ) -> tuple[str, str, str] | None:
        """C8 applies only to non-streaming spoken replies with the flag on."""
        if not voice_mode or response_sink is not None:
            return None
        if getattr(self._settings, "two_depth_answers_enabled", False) is not True:
            return None
        from rex.response.two_depth import ContinuationStore

        source = getattr(turn_context.source, "value", turn_context.source)
        return ContinuationStore.key(turn_context.user_id, str(source), turn_context.device_id)

    @staticmethod
    def _should_check_response_cache(intent: Any) -> bool:
        """Live information and a pending timer choice require an actual tool check."""
        from rex.timekeeping.voice_selection import current_voice_timer_selection

        return (
            getattr(intent, "intent_type", None) != "current_info"
            and current_voice_timer_selection.get() is None
        )

    async def generate_reply(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        event_observer: EventObserver | None = None,
    ) -> str:
        """Generate one verified reply through the canonical TurnEngine pipeline."""
        effective_user_id = self._resolve_request_user_id(active_user_id)
        turn_context = self._build_turn_context(effective_user_id, voice_mode=voice_mode)
        observer = self._compose_event_observer(event_observer)
        latency_provider, latency_model = self._latency_provider_model()
        latency_trace = LatencyTrace(
            channel="voice" if voice_mode else "chat",
            provider=latency_provider,
            model=latency_model,
            settings_id="voice" if voice_mode else "text",
        )
        return await self._get_or_create_turn_engine().execute_async(
            turn_context,
            lambda turn_events: self._run_reply_turn(
                turn_events,
                turn_context=turn_context,
                transcript=transcript,
                voice_mode=voice_mode,
                active_user_id=active_user_id,
                effective_user_id=effective_user_id,
                latency_trace=latency_trace,
                latency_event="chat_latency",
            ),
            on_event=observer,
        )

    def _begin_request(
        self, transcript: str
    ) -> tuple[Callable[[], None] | None, ModelRouteDecision | None]:
        """Apply one request-scoped model route and return its cleanup callback."""
        router = getattr(self, "_router", None)
        base_model: str | None = getattr(self._llm, "model_name", None)
        decision: ModelRouteDecision | None = None
        cleanup: Callable[[], None] | None = None
        if router is None:
            return cleanup, decision

        routing_cfg = getattr(self._settings, "model_routing", None)
        if isinstance(router, ModelRouter):
            decision = router.decide(
                transcript,
                routing_config=routing_cfg,
                current_model=base_model or "",
                routing_mode=str(
                    getattr(self._settings, "llm_routing_mode", "local_preferred")
                    or "local_preferred"
                ),
                provider=str(
                    getattr(self._settings, "llm_provider", "")
                    or getattr(self._llm, "provider", None)
                    or ""
                ),
            )
            if decision.fallback_reason == "local_only_provider_conflict":
                raise ConfigurationError(
                    "llm_routing_mode='local_only' requires a local LLM provider."
                )
            if decision.fallback_reason == "cloud_provider_unconfigured":
                raise ConfigurationError(
                    "llm_routing_mode='cloud_only' requires an explicitly configured cloud provider."
                )
            resolved = decision.model
            category = decision.category
        else:
            category = router.classify(transcript)
            resolved = router.resolve_model(category, routing_cfg)

        if resolved and resolved != base_model:
            logger.debug("model_router: classified as %s, using %s", category, resolved)
            supports_scoped_model = callable(
                getattr(type(self._llm), "set_request_model", None)
            ) and callable(getattr(type(self._llm), "reset_request_model", None))
            if supports_scoped_model:
                set_request_model = self._llm.set_request_model
                reset_request_model = self._llm.reset_request_model
                token = set_request_model(resolved)

                def _reset_scoped_model() -> None:
                    reset_request_model(token)

                cleanup = _reset_scoped_model
            elif hasattr(self._llm, "model_name"):
                self._llm.model_name = resolved

                def _restore_legacy_model() -> None:
                    self._llm.model_name = base_model

                cleanup = _restore_legacy_model
        else:
            logger.debug(
                "model_router: classified as %s, using %s",
                category,
                base_model or "default",
            )
        return cleanup, decision

    @staticmethod
    def _end_request(cleanup: Callable[[], None] | None) -> None:
        """Restore request-local model state without mutating other turns."""
        if cleanup is not None:
            cleanup()

    async def _run_plugins(self, transcript: str) -> list[str]:
        from rex.runtime.cancellation import (  # noqa: PLC0415
            TurnCancelledError,
            await_with_cancellation,
        )

        loop = asyncio.get_running_loop()
        results: list[str] = []
        for spec in self._plugins:
            try:
                result = await await_with_cancellation(
                    loop.run_in_executor(None, spec.plugin.process, transcript)
                )
            except TurnCancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.warning("Plugin %s failed: %s", spec.name, exc)
                continue
            if result:
                results.append(str(result))
        return results

    # Context building constants and methods have been extracted to
    # rex.context.builder.ContextBuilder (US-014).  The thin delegates below
    # preserve backward compatibility for tests that call these methods directly.

    @property
    def _VOICE_CONCISE_INSTRUCTION(self) -> str:  # noqa: N802
        from .context.builder import _VOICE_CONCISE_INSTRUCTION

        return _VOICE_CONCISE_INSTRUCTION

    def _model_context_budget(self, voice_mode: bool = False) -> ModelContextBudget:
        """REV-08: budget for this request's actually selected provider/model.

        Read at every context build, after routing has set the request-local
        model, so a routed or substituted model is re-budgeted rather than
        reusing the configured default's window.
        """
        llm = getattr(self, "_llm", None)
        provider = getattr(llm, "provider", None)
        model: str | None = None
        active = getattr(llm, "active_model_name", None)
        if callable(active):
            try:
                model = str(active())
            except Exception:  # noqa: BLE001 - fall back to the configured model
                model = None
        if model is None and llm is not None:
            model = getattr(llm, "model_name", None)
        # IR-04: use the selected model's real tokenizer when it is already
        # loaded, and reserve room for native tool schemas sent with the call.
        loaded_metadata = getattr(llm, "loaded_context_metadata_for_request", None)
        if callable(loaded_metadata):
            tokenizer, resident_window = loaded_metadata()
        else:
            loaded_tokenizer = getattr(llm, "loaded_tokenizer_for_request", None)
            loaded_window = getattr(llm, "loaded_context_window_for_request", None)
            tokenizer = loaded_tokenizer() if callable(loaded_tokenizer) else None
            resident_window = loaded_window() if callable(loaded_window) else None
        count_tokens = tokenizer_counter(tokenizer)
        tool_schemas: list[Any] = []
        request_tools = getattr(llm, "request_tool_schemas", None)
        if callable(request_tools):
            try:
                tool_schemas = list(request_tools())
            except Exception:  # noqa: BLE001 - budget stays valid without tools
                tool_schemas = []
        return resolve_model_budget(
            getattr(self, "_settings", None),
            provider=provider if isinstance(provider, str) else None,
            model=model if isinstance(model, str) else None,
            voice_mode=voice_mode,
            count_tokens=count_tokens,
            tokenizer_name=f"model:{model}" if count_tokens is not None else None,
            tokenizer_instance=tokenizer,
            tool_schemas=tool_schemas,
            resident_context_window=resident_window,
        )

    def _get_or_create_situational_assembler(self):
        """Return the privacy-bound assembler for commute advice."""
        assembler = getattr(self, "_situational_assembler", None)
        if assembler is not None:
            return assembler
        from .context.situational import SituationalAssembler

        calendar = getattr(self, "_calendar_service", None)
        if calendar is None:
            try:
                calendar = get_calendar_service()
            except Exception:
                calendar = None
        assembler = SituationalAssembler(
            source_policy_store=self._get_or_create_context_source_policy(),
            calendar_service=calendar,
            current_info_readers=getattr(self, "_situational_current_info_readers", None),
        )
        self._situational_assembler = assembler
        return assembler

    def _get_or_create_proactive_evaluator(self):
        evaluator = getattr(self, "_proactive_evaluator", None)
        if evaluator is None:
            from .proactivity.evaluator import ProactiveOpportunityEvaluator

            evaluator = ProactiveOpportunityEvaluator()
            self._proactive_evaluator = evaluator
        return evaluator

    def _get_or_create_context_privacy_service(self):
        service = getattr(self, "_context_privacy_service", None)
        if service is None:
            from .context.privacy import get_context_privacy_service

            service = get_context_privacy_service()
            self._context_privacy_service = service
        return service

    def _contextual_daily_limit_for_owner(self, user_id: str) -> int:
        privacy = self._get_or_create_context_privacy_service()
        settings = privacy.preference_store.get(user_id)
        return settings.contextual_daily_limit if settings.proactive_assistance else 0

    def review_recent_friction(
        self, user_id: str, recorder: FlightRecorder | None
    ) -> dict[str, Any] | None:
        """Build a content-free report for an already authorized owner visit."""
        from rex.runtime.friction import friction_report_for_owner

        return friction_report_for_owner(self._settings, recorder, user_id)

    def review_deferred_contextual_suggestions(
        self, user_id: str, *, is_current_visit: Callable[[], bool] = lambda: True
    ) -> tuple[str, ...]:
        """Project current advice for an already authorized owner visit."""
        from .output_routing.runtime import optional_output_in_quiet_hours

        engine = self._suggestion_engine if hasattr(self, "_suggestion_engine") else None
        if engine is None:
            return ()

        def can_review() -> bool:
            return (
                is_current_visit()
                and self._contextual_daily_limit_for_owner(user_id) > 0
                and is_current_visit()
                and not optional_output_in_quiet_hours(user_id)
                and is_current_visit()
            )

        return engine.review_deferred_contextual(
            user_id, can_review=can_review, is_current_visit=is_current_visit
        )

    def record_calendar_review(
        self,
        user_id: str,
        events: list[CalendarEvent],
        observed_at: datetime,
        may_reuse: Callable[[], bool],
    ) -> None:
        """Evaluate an existing authorized resident observation for passive review."""
        from .output_routing.runtime import optional_output_in_quiet_hours
        from .proactivity.models import ProactiveCandidate

        engine = getattr(self, "_suggestion_engine", None)
        if engine is None:
            return

        def current_source() -> ContextSourcePolicy | None:
            if not (
                may_reuse()
                and self._get_or_create_context_privacy_service()
                .preference_store.get(user_id)
                .proactive_assistance
                is True
                and may_reuse()
                and not optional_output_in_quiet_hours(user_id)
                and may_reuse()
            ):
                return None
            source = self._get_or_create_context_source_policy().context_eligible_policy(
                "integration:calendar", subject_user_id=user_id, requester_user_id=user_id
            )
            return source if may_reuse() else None

        observed_source = current_source()

        def still_authorized(candidate: ProactiveCandidate) -> bool:
            return (
                observed_source is not None
                and current_source() == observed_source
                and candidate.expires_at is not None
                and datetime.now(UTC) < candidate.expires_at
            )

        candidate = (
            self._get_or_create_proactive_evaluator().calendar_overlap(
                user_id, events, observed_at=observed_at
            )
            if observed_source is not None
            else None
        )
        engine.update_calendar_review(user_id, candidate, still_authorized=still_authorized)

    def _prepare_contextual_suggestion(self, user_id: str, *, response_text: str) -> None:
        """Queue one high-signal contextual suggestion without widening authority."""
        from .output_routing.runtime import optional_output_in_quiet_hours
        from .proactivity.models import ProactiveCandidate

        engine = getattr(self, "_suggestion_engine", None)
        if engine is None or "?" in response_text:
            return
        try:
            privacy = self._get_or_create_context_privacy_service()

            def can_suggest() -> bool:
                return privacy.preference_store.get(
                    user_id
                ).proactive_assistance is True and not optional_output_in_quiet_hours(user_id)

            def can_enrich() -> bool:
                return can_suggest() and engine.can_offer_contextual_suggestion(user_id)

            if not can_enrich():
                return
            assembler = self._get_or_create_situational_assembler()
            evaluator = self._get_or_create_proactive_evaluator()
            if not can_suggest():
                return
            snapshot = assembler.build_for_commute(user_id=user_id, can_read_calendar=can_suggest)
            if not can_suggest() or not assembler.sources_are_eligible(
                user_id, snapshot.source_ids
            ):
                return
            required = evaluator.required_current_info(snapshot, at=assembler.current_time())
            if required and can_enrich():

                def can_continue_enrichment() -> bool:
                    return can_suggest() and bool(
                        evaluator.required_current_info(snapshot, at=assembler.current_time())
                    )

                def observation_is_current(
                    name: str, observations: SituationalSnapshot, at: datetime
                ) -> bool:
                    # Weather cannot justify sharing the destination when the traffic
                    # observation already rules out the combined advice.
                    return (
                        name != "weather"
                        or evaluator.traffic_delay_for_advice(observations, at=at) is not None
                    )

                snapshot = assembler.enrich_current_info(
                    snapshot,
                    required=required,
                    can_continue=can_continue_enrichment,
                    can_read_more=lambda _name, _observations: engine.can_offer_contextual_suggestion(
                        user_id
                    ),
                    read_before=evaluator.current_info_deadline(snapshot),
                    observation_is_current=observation_is_current,
                )
            candidates = evaluator.evaluate(snapshot, at=assembler.current_time())
            if candidates:

                def still_authorized(candidate: ProactiveCandidate) -> bool:
                    def can_use_candidate() -> bool:
                        return can_suggest() and (
                            candidate.expires_at is None
                            or assembler.current_time() < candidate.expires_at
                        )

                    return (
                        can_use_candidate()
                        and assembler.sources_are_eligible(user_id, candidate.source_ids)
                        and can_use_candidate()
                        and assembler.current_info_consents_are_current(snapshot)
                        and can_use_candidate()
                    )

                engine.get_contextual_suggestion(
                    candidates,
                    user_id=user_id,
                    still_authorized=still_authorized,
                    current_time=assembler.current_time,
                )
        except Exception as exc:
            logger.debug("Contextual suggestion evaluation skipped: %s", type(exc).__name__)

    def _get_or_create_response_builder(self):
        """Return self._response_builder, creating one lazily for __new__-based tests."""
        rb = getattr(self, "_response_builder", None)
        if rb is None:
            from .response.builder import ResponseBuilder

            rb = ResponseBuilder(
                settings=getattr(self, "_settings", None),
                response_cache=getattr(self, "_response_cache", None),
                suggestion_engine=getattr(self, "_suggestion_engine", None),
                followup_engine=getattr(self, "_followup_engine", None),
            )
            self._response_builder = rb
        return rb

    def _get_or_create_action_dispatcher(self):
        """Return self._action_dispatcher, creating one lazily for __new__-based tests."""
        ad = getattr(self, "_action_dispatcher", None)
        if ad is None:
            from .actions.dispatcher import ActionDispatcher

            ad = ActionDispatcher(
                context_builder=self._get_or_create_context_builder(),
                llm=getattr(self, "_llm", None),
                result_handler=getattr(self, "_result_handler", None),
                ha_bridge=getattr(self, "_ha_bridge", None),
                tool_dispatcher=getattr(self, "_tool_dispatcher", None),
                skill_trainer=getattr(self, "_skill_trainer", None),
                skill_registry=getattr(self, "_skill_registry", None),
                skill_router=getattr(self, "_skill_router", None),
                shopping_list_handler=getattr(self, "_shopping_list_handler", None),
                music_handler=None,
                device_state_handler=getattr(self, "_device_state_handler", None),
                suggestion_engine=getattr(self, "_suggestion_engine", None),
                pattern_entries=getattr(self, "_pattern_entries", None),
                active_context_store=self._get_or_create_active_context_store(),
                build_tool_context_fn=self._build_tool_context,
                model_call_fn_builder=self._build_tool_model_call,
                run_plugins_fn=self._run_plugins,
            )
            self._action_dispatcher = ad
        return ad

    def _get_or_create_intent_router(self):
        """Return self._intent_router, creating one lazily for __new__-based tests."""
        ir = getattr(self, "_intent_router", None)
        if ir is None:
            from .intent.router import IntentRouter

            ir = IntentRouter(tool_context_fn=self._build_tool_context)
            self._intent_router = ir
        return ir

    def _get_or_create_active_context_store(self):
        """Return the canonical short-lived active-reference store."""
        store = getattr(self, "_active_context_store", None)
        if store is None:
            from .context.active import get_active_context_store

            store = get_active_context_store()
            self._active_context_store = store
        return store

    def _get_or_create_context_source_policy(self):
        """Return the canonical source-policy store, creating it lazily."""
        store = getattr(self, "_context_source_policy", None)
        if store is None:
            from .context.source_policy import ContextSourcePolicyStore

            store = ContextSourcePolicyStore()
            self._context_source_policy = store
        return store

    def _get_or_create_context_builder(self):
        """Return self._context_builder, creating one lazily for __new__-based tests."""
        cb = getattr(self, "_context_builder", None)
        if cb is None:
            from .context.builder import ContextBuilder

            cb = ContextBuilder(
                settings=getattr(self, "_settings", None),
                history=[],
                user_id=getattr(self, "_user_id", None),
                followup_engine=getattr(self, "_followup_engine", None),
                history_provider=lambda user_id=None: self._history_for(
                    user_id if user_id is not None else self._require_user_id()
                ),
                source_policy_store=self._get_or_create_context_source_policy(),
                active_context_store=self._get_or_create_active_context_store(),
                model_budget_provider=self._model_context_budget,
            )
            self._context_builder = cb
        return cb

    def _build_system_context(self) -> str:
        """Delegate to ContextBuilder.build_system_context() (US-014)."""
        return self._get_or_create_context_builder().build_system_context()  # type: ignore[no-any-return]

    def _build_prompt(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        tool_context: str | None = None,
    ) -> str:
        """Delegate to ContextBuilder.build() (US-014)."""
        return (  # type: ignore[no-any-return]
            self._get_or_create_context_builder()
            .build(
                transcript,
                voice_mode=voice_mode,
                active_user_id=active_user_id,
                tool_context=tool_context,
            )
            .prompt
        )

    def _build_messages(
        self,
        transcript: str,
        *,
        voice_mode: bool = False,
        active_user_id: str | None = None,
        tool_context: str | None = None,
    ) -> list[dict[str, str]]:
        """Delegate to ContextBuilder.build() (US-014)."""
        return (  # type: ignore[no-any-return]
            self._get_or_create_context_builder()
            .build(
                transcript,
                voice_mode=voice_mode,
                active_user_id=active_user_id,
                tool_context=tool_context,
            )
            .messages
        )

    def _get_or_create_location_context_service(self):
        """Return the canonical per-user location service, creating it lazily."""
        service = getattr(self, "_location_context_service", None)
        if service is None:
            from .context.location_policy import LocationContextService, LocationGrantStore

            grants = LocationGrantStore(
                source_policy_store=self._get_or_create_context_source_policy()
            )
            service = LocationContextService(grant_store=grants)
            self._location_context_service = service
        return service

    def _build_tool_context(self, user_id: str | None = None) -> dict[str, str]:
        """Return static defaults plus authorized user-specific location context."""
        ctx: dict[str, str] = {}
        settings = getattr(self, "_settings", None)

        location: str | None = getattr(settings, "default_location", None)
        timezone: str | None = getattr(settings, "default_timezone", None)
        if location:
            ctx["location"] = location
        if timezone:
            ctx["timezone"] = timezone

        if user_id is not None:
            from .context.location_policy import LocationUsePurpose

            service = self._get_or_create_location_context_service()
            personal = service.get_for_assistance(user_id, LocationUsePurpose.TOOL_CONTEXT)
            if personal is not None:
                if personal.city:
                    ctx["location"] = personal.city
                if personal.timezone:
                    ctx["timezone"] = personal.timezone

        return ctx

    def _build_tool_model_call(self, transcript: str, *, user_id: str | None = None):
        # Tool re-prompts read the same user's history as the rest of the
        # request; missing identity fails closed (issue #303).
        history = self._history_for(user_id) if user_id is not None else self._history
        base_messages = [
            {"role": "system", "content": self._context_builder.build_system_context()},
            {
                "role": "system",
                "content": (
                    "A tool has already been executed for the user's request. "
                    "Use the tool result to answer the user directly in plain language. "
                    "Do not emit TOOL_REQUEST. "
                    "Do not output JSON. "
                    "Do not request another tool unless the tool result is missing or invalid."
                ),
            },
            *[{"role": turn.speaker, "content": turn.text} for turn in history[-4:]],
            {"role": "user", "content": transcript},
        ]

        def model_call(tool_message: dict[str, str]) -> str:
            messages = base_messages + [
                {
                    "role": "system",
                    "content": (
                        "The next message is the tool result. "
                        "Answer the user naturally using that result. "
                        "Do not emit TOOL_REQUEST. "
                        "Do not output JSON."
                    ),
                },
                tool_message,
            ]

            reply = self._llm.generate(messages=messages)

            if isinstance(reply, str) and reply.lstrip().startswith("TOOL_REQUEST:"):
                messages.extend(
                    [
                        {"role": "assistant", "content": reply},
                        {
                            "role": "system",
                            "content": (
                                "That was incorrect. "
                                "You already have the tool result. "
                                "Answer the user directly in one short natural sentence. "
                                "Do not emit TOOL_REQUEST. "
                                "Do not output JSON."
                            ),
                        },
                    ]
                )
                reply = self._llm.generate(messages=messages)

            return reply

        return model_call

    def history(self) -> list[ConversationTurn]:
        return list(self._history)

    def _log_turn(self, transcript: str, reply: str, *, user_id: str | None = None) -> None:
        # Resolve and validate the owner before any filesystem path is built:
        # transcripts are written under a per-user directory and must never
        # land under an invented or unvalidated identity (issue #303).
        uid = user_id if user_id is not None else getattr(self, "_user_id", None)
        if uid is None:
            raise IdentityRequiredError(_IDENTITY_REQUIRED_MESSAGE)
        uid = validate_user_id(uid)
        # Transcript files have a separate opt-out from conversation history.
        if not transcripts_permitted(getattr(self, "_settings", None)):
            return
        try:
            self._transcripts_dir.mkdir(parents=True, exist_ok=True)
            user_dir = self._transcripts_dir / uid
            user_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now(UTC)
            file_path = user_dir / f"{timestamp:%Y-%m-%d}.txt"
            with file_path.open("a", encoding="utf-8") as handle:
                handle.write(f"{timestamp:%H:%M:%S} user: {transcript.strip()}\n")
                handle.write(f"{timestamp:%H:%M:%S} assistant: {reply.strip()}\n\n")
        except Exception:  # pragma: no cover - logging must not break replies
            logger.exception("Failed to persist transcript entry")


__all__ = ["Assistant", "ConversationTurn", "PluginSpec"]
