"""Auto tool selection — map user intent to tools (US-TD-002/US-TD-003).

``ToolDispatcher.select_tools()`` maps a user message to a small set of
registered tools through permission-aware hybrid capability retrieval. ``execute_tools()`` invokes
each selected tool with a configurable timeout and a single retry on
transient network errors.

Canonical implementation of ``ToolDispatcherProtocol`` (see
``rex.tools.protocol``).  The ``dispatch(name, args, context)`` signature
defined in the protocol will be added to this class in a follow-up story;
the current ``execute_tools()`` API is preserved for backward compatibility.
"""

from __future__ import annotations

import logging
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from threading import Lock
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from weakref import ref

from rex.capabilities.recovery import (
    CapabilityGapResolver,
    ExternalCapabilityCandidate,
    RecoveryActionKind,
    RecoveryPlan,
    looks_like_action_request,
    looks_like_capability_request,
)
from rex.capabilities.registry import Capability
from rex.capabilities.retrieval import CapabilityRetriever
from rex.runtime.cancellation import TurnCancellation, current_turn_cancellation

from .execution import _is_auth_error as _is_auth_error
from .execution import _is_transient_error as _is_transient_error
from .registry import Tool, ToolRegistry

if TYPE_CHECKING:
    from .protocol import ToolResult

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Error classification helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# ToolDispatcher
# ---------------------------------------------------------------------------

_DEFAULT_TIMEOUT: float = 10.0

# Outstanding (issued but not yet projected) receipts per dispatcher.  The
# bound keeps a long-lived dispatcher from growing without limit when a caller
# never projects a receipt; the oldest outstanding receipts expire first.
_MAX_OUTSTANDING_RECEIPTS: int = 256


@dataclass(frozen=True, slots=True)
class _CanonicalRetrievalReceipt:
    """A dispatcher-local, single-use receipt for a completed canonical retrieval.

    A receipt is data, not authority: projection succeeds only when this exact
    object is still outstanding in the issuing dispatcher, was issued for the
    same requester, and is admitted into that requester's per-turn
    ``EvidenceLedger``.  Projection consumes the receipt, so it cannot be
    replayed into a later turn or another user's response.
    """

    tool_name: str
    output: Any
    request_id: str | None
    retrieved_at: datetime
    requester_user_id: str | None


class ToolDispatcher:
    """Select and execute tools from a registry.

    Args:
        registry: The ``ToolRegistry`` to pull tools from.
        config: Optional ``AppConfig`` instance.  Used to filter unavailable
            tools and to read ``tool_timeout_seconds``.  When *None* all
            registered tools are candidates and the default timeout applies.

    Usage::

        dispatcher = ToolDispatcher(registry, config=app_config)
        tools = dispatcher.select_tools("What's the weather and check my email?")
        results = dispatcher.execute_tools(tools, message)
        context = dispatcher.format_tool_context(results)
    """

    def __init__(
        self,
        registry: ToolRegistry,
        config: Any = None,
        *,
        mcp_candidates: tuple[ExternalCapabilityCandidate, ...] = (),
        openapi_candidates: tuple[ExternalCapabilityCandidate, ...] = (),
        retrieval_clock: Callable[[], datetime] | None = None,
        private_retrieval_handler: Callable[..., Any] | None = None,
    ) -> None:
        self._registry = registry
        self._config = config
        self._timeout_seconds: float = float(
            getattr(config, "tool_timeout_seconds", _DEFAULT_TIMEOUT) or _DEFAULT_TIMEOUT
        )
        self._capability_retriever = CapabilityRetriever(
            registry.capability_registry,
            config=config,
            candidate_filter=self._tool_candidate_enabled,
        )
        # Retrieval records remain data.  A receipt is issued only after the
        # canonical lifecycle has run and is retained in this dispatcher's
        # identity ledger.  Do not expose an issuer/projection factory from
        # rex.evidence: ordinary producers must not register metadata.
        from rex.evidence import (  # noqa: PLC0415
            PrivateRetrievalRecord,
            WeatherRetrievalRecord,
            WebSearchRetrievalRecord,
        )
        from rex.openclaw.tools.weather_tool import (
            weather_now as _canonical_weather_handler,  # noqa: PLC0415
        )
        from rex.tools.registry import _web_search_handler  # noqa: PLC0415

        # Keep the live store in this dispatcher's closures. The caller checks
        # guard first-party misuse, not arbitrary code running in this process.
        outstanding: OrderedDict[
            int, tuple[_CanonicalRetrievalReceipt, TurnCancellation | None]
        ] = OrderedDict()
        receipts_lock = Lock()
        issuer = ref(self)
        canonical_dispatch = _CANONICAL_DISPATCH_CODE
        canonical_projection = _CANONICAL_PROJECTION_CODE

        def issue_receipt(receipt: _CanonicalRetrievalReceipt) -> None:
            caller = sys._getframe(1)
            if (
                caller.f_code is not canonical_dispatch
                or caller.f_locals.get("self") is not issuer()
            ):
                raise PermissionError("retrieval receipts are issued only by canonical dispatch")
            turn = current_turn_cancellation()
            with receipts_lock:
                outstanding[id(receipt)] = (receipt, turn)
                if len(outstanding) > _MAX_OUTSTANDING_RECEIPTS:
                    outstanding.popitem(last=False)

        def consume_receipt(
            receipt: Any, requester_user_id: str | None
        ) -> _CanonicalRetrievalReceipt:
            caller = sys._getframe(1)
            if (
                caller.f_code is not canonical_projection
                or caller.f_locals.get("self") is not issuer()
            ):
                raise ValueError("evidence requires a canonical retrieval receipt")
            turn = current_turn_cancellation()
            with receipts_lock:
                entry = outstanding.get(id(receipt))
                if entry is None or entry[0] is not receipt:
                    raise ValueError("evidence requires a canonical retrieval receipt")
                canonical, issued_turn = entry
                if issued_turn is not turn or (turn is not None and turn.cancelled):
                    raise ValueError("retrieval receipt is not for the current turn")
                if canonical.requester_user_id != requester_user_id:
                    raise ValueError("retrieval receipt is not authorized for this requester")
                del outstanding[id(receipt)]
                return canonical

        self.__issue_receipt = issue_receipt
        self.__consume_receipt = consume_receipt
        # Ledger admission is confined to the receipt projection method below.
        # There is no module/class registry: ordinary producers have no
        # callable that upgrades their SourceEvidence to canonical provenance.
        self._web_search_retrieval_record_type = WebSearchRetrievalRecord
        self._weather_retrieval_record_type = WeatherRetrievalRecord
        self._canonical_web_search_handler = _web_search_handler
        # A tool name is routing metadata, not provenance. Only the
        # provider-backed built-in weather handler may create a receipt.
        self._canonical_weather_handler = _canonical_weather_handler
        # The reader is injected by the owner-authorized private retrieval
        # boundary.  It must apply its own document/source policy before
        # returning a PrivateRetrievalRecord; a same-name registry handler is
        # deliberately insufficient.
        self._canonical_private_retrieval_handler = private_retrieval_handler
        self._private_retrieval_record_type = PrivateRetrievalRecord
        self._retrieval_clock = retrieval_clock or (lambda: datetime.now(UTC))
        self._gap_resolver = CapabilityGapResolver(
            registry.capability_registry,
            mcp_candidates=mcp_candidates,
            openapi_candidates=openapi_candidates,
            config=config,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _tool_candidate_enabled(self, card: Capability) -> bool:
        tool = self._registry.get(card.id)
        return tool is not None and tool.enabled

    def select_tools(
        self,
        message: str,
        *,
        user_id: str | None = None,
        granted_permissions: set[str] | frozenset[str] | None = None,
    ) -> list[Tool]:
        """Return a small, security-filtered hybrid-ranked tool set.

        Canonical Capability retrieval filters current-user authorization, identity
        scope, configured/enabled state, health, and risk before any lexical or
        semantic ranking is performed. Semantic evidence is local-only and falls
        back deterministically to lexical scoring if unavailable.
        """
        matches = self._capability_retriever.retrieve(
            message,
            user_id=user_id,
            granted_permissions=granted_permissions,
        )
        selected: list[Tool] = []
        for match in matches:
            tool = self._registry.get(match.capability.id)
            if tool is None:
                continue
            selected.append(tool)
            logger.debug(
                "tool_dispatcher: selected tool=%r score=%.3f evidence=%s",
                tool.name,
                match.score,
                ",".join(match.reasons),
            )
        return selected

    def select_tools_for_user(
        self,
        message: str,
        *,
        user_id: str,
        granted_permissions: set[str] | frozenset[str] | None = None,
    ) -> list[Tool]:
        """Select tools with the current user's live authorization context."""
        return self.select_tools(
            message,
            user_id=user_id,
            granted_permissions=granted_permissions,
        )

    def recovery_plan(
        self,
        message: str,
        *,
        user_id: str | None = None,
        granted_permissions: set[str] | frozenset[str] | None = None,
    ) -> RecoveryPlan | None:
        """Return a non-executing recovery plan after ordinary tool selection fails."""
        if not looks_like_action_request(message):
            return None
        permissions = self._resolve_permissions_for_recovery(user_id, granted_permissions)
        plan = self._gap_resolver.resolve(
            message,
            user_id=user_id,
            granted_permissions=permissions,
            allow_build=looks_like_capability_request(message),
        )
        if not plan.actions and not plan.blocked:
            return None
        # An enabled/authorized local tool should have been returned by select_tools.
        # Do not hide a dispatcher mismatch behind a misleading "use it" recovery card.
        if plan.actions and plan.actions[0].kind is RecoveryActionKind.USE_CAPABILITY:
            return None
        return plan

    @staticmethod
    def _resolve_permissions_for_recovery(
        user_id: str | None,
        granted_permissions: set[str] | frozenset[str] | None,
    ) -> frozenset[str]:
        if granted_permissions is not None:
            return frozenset(granted_permissions)
        if not user_id:
            return frozenset()
        try:
            from rex.permissions import get_permissions  # noqa: PLC0415

            return frozenset(get_permissions(user_id))
        except Exception:
            logger.exception("tool_dispatcher: failed to resolve permissions for recovery")
            return frozenset()

    def execute_tools(
        self, tools: list[Tool], message: str, *, user_id: str | None = None
    ) -> dict[str, Any]:
        """Invoke *tools* with timeout + one-retry on transient errors.

        Each handler is called with ``transcript=message``.  For each tool:

        * If the call succeeds within the timeout the result is stored.
        * If the call times out the message
          ``"I couldn't reach {name} in time"`` is stored.
        * If the call raises a transient error (network, HTTP 5xx) it is
          retried **once**.  Auth errors are never retried.
        * All invocations are logged with tool name, duration, and
          success/failure.

        Args:
            tools:   Tools to execute (from :meth:`select_tools`).
            message: The user message passed as ``transcript`` kwarg.
            user_id: Active user identifier forwarded to each tool handler as
                     ``_user_id`` so that user-scoped tools (e.g. email) can
                     enforce per-user access control.

        Returns:
            Dict mapping tool name to its result (or error/timeout string).
        """
        return self.execute_tools_with_receipts(tools, message, user_id=user_id)[0]

    def execute_tools_with_receipts(
        self, tools: list[Tool], message: str, *, user_id: str | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Execute tools and retain canonical execution receipts for retrievals.

        Compatibility callers use :meth:`execute_tools`; the ActionDispatcher
        uses this method when it must convert a live tool result into evidence.
        """
        results: dict[str, Any] = {}
        receipts: dict[str, Any] = {}
        for tool in tools:
            start = time.monotonic()
            result = self.dispatch(
                tool.name,
                {"transcript": message},
                {"user_id": user_id} if user_id is not None else {},
            )
            duration = time.monotonic() - start
            logger.info(
                "tool_dispatcher: %r %.3fs %s",
                tool.name,
                duration,
                "ok" if result.success else result.status,
            )
            if result.success:
                results[tool.name] = result.output
                if getattr(result, "retrieval_receipt", None) is not None:
                    receipts[tool.name] = result.retrieval_receipt
            elif result.error == "Execution timed out":
                results[tool.name] = f"I couldn't reach {tool.name} in time"
            else:
                results[tool.name] = (
                    f"[tool error: {result.detail or result.error or 'unknown error'}]"
                )
        return results, receipts

    def dispatch(
        self,
        name: str,
        args: dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        read_guard: Callable[[Tool], None] | None = None,
        registration_guard: Callable[[Tool | None], bool] | None = None,
        effect_admission: Callable[[], bool] | None = None,
        agent_plan_step: str | None = None,
    ) -> ToolResult:
        """Implements ``ToolDispatcherProtocol.dispatch()``.

        Looks up *name* in the registry and invokes its handler with *args*
        as keyword arguments.  Returns a ``ToolResult`` (from
        :mod:`rex.tools.protocol`).

        Args:
            name:    Tool name to invoke.
            args:    Keyword arguments forwarded to the handler.
            context: Trusted execution context for policy and correlation.
            read_guard: Optional live admission check for each safe read attempt.
            registration_guard: Trusted check for the exact reviewed tool registration.
            effect_admission: Trusted single-use admission consumed once, immediately
                before the handler runs; a refusal is a denial with no effect.
            agent_plan_step: Trusted compiler step ID for an admitted agent read.

        Returns:
            ``ToolResult(success=True, output=...)`` on success or
            ``ToolResult(success=False, error=...)`` on failure / timeout.
        """
        from rex.tools.execution import ToolExecutionLifecycle
        from rex.tools.protocol import ToolResult  # local import — avoids circular dependency

        tool = self._registry.get(name)
        if registration_guard is not None and registration_guard(tool) is not True:
            return ToolResult(success=False, status="denied", error="Reviewed tool changed")
        if tool is None:
            return ToolResult(success=False, error=f"Unknown tool: {name!r}")
        if read_guard is not None and (tool.operation != "read" or tool.risk != "safe"):
            return ToolResult(success=False, status="denied", error="Reviewed reads only")

        from rex.agents.invocation import current_agent_invocation

        if current_agent_invocation() is not None and (
            tool.operation != "read" or tool.risk != "safe"
        ):
            return ToolResult(
                success=False, status="denied", error="Agent tool policy denied dispatch"
            )

        from rex.mobile_api.action_context import authorized_mobile_tool  # noqa: PLC0415

        available = self._config is None or tool in self._registry.available_tools(self._config)

        def registration_is_current() -> bool:
            return (
                registration_guard is not None
                and self._registry.get(name) is tool
                and registration_guard(tool) is True
            )

        handler = tool.handler
        requester = (context or {}).get("user_id")
        with authorized_mobile_tool(
            tool.name,
            capability_tags=tool.capability_tags,
            operation=getattr(tool, "operation", None),
            arguments=args,
        ):
            result = ToolExecutionLifecycle().execute(
                tool,
                args,
                context,
                timeout_seconds=self._timeout_seconds,
                available=available,
                runtime_config=self._config,
                agent_registry=self._registry,
                before_read=(lambda: read_guard(tool)) if read_guard is not None else None,
                registration_is_current=(
                    registration_is_current if registration_guard is not None else None
                ),
                effect_admission=effect_admission,
                agent_plan_step=agent_plan_step,
            )
        # Tool metadata and the caller's context can change during a retrieval.
        if (
            tool.name != name
            or tool.handler is not handler
            or (context or {}).get("user_id") != requester
        ):
            return result
        receipt_output: Any | None = None
        if (
            result.success
            and tool.name == "weather_now"
            and tool.handler is self._canonical_weather_handler
            and isinstance(result.output, dict)
        ):
            try:
                receipt_output = self._weather_retrieval_record_type.from_provider(result.output)
            except ValueError:
                logger.warning("tool_dispatcher: canonical weather output was not evidence-safe")
        elif result.success and (
            tool.name == "web_search"
            and tool.handler is self._canonical_web_search_handler
            and isinstance(result.output, self._web_search_retrieval_record_type)
        ):
            receipt_output = result.output
        elif result.success and (
            tool.name == "private_document_search"
            and tool.handler is self._canonical_private_retrieval_handler
            and isinstance(result.output, self._private_retrieval_record_type)
            and result.output.owner_user_id == (context or {}).get("user_id")
        ):
            receipt_output = result.output
        if receipt_output is not None:
            receipt = _CanonicalRetrievalReceipt(
                tool_name=tool.name,
                output=receipt_output,
                request_id=result.request_id,
                retrieved_at=self._retrieval_clock(),
                requester_user_id=requester if isinstance(requester, str) else None,
            )
            self.__issue_receipt(receipt)
            result.retrieval_receipt = receipt
        return result

    def source_from_retrieval_receipt(
        self,
        receipt: Any,
        *,
        requester_user_id: str | None = None,
        ledger: Any = None,
    ) -> Any:
        """Consume a receipt issued by this dispatcher into the turn's ledger.

        Fails closed for a look-alike receipt, a receipt from another
        dispatcher, an already-consumed receipt, a receipt issued for another
        requester, a ledger bound to another requester, or a missing ledger.
        Private receipts additionally require the same owner-authorized reader
        and requester identity that produced the retrieval.
        """
        from rex.evidence import (  # noqa: PLC0415
            EvidenceLedger,
            PrivateRetrievalRecord,
            SourceEvidence,
            TrustLevel,
            VerificationStatus,
            WeatherRetrievalRecord,
            WebSearchRetrievalRecord,
        )

        if not isinstance(ledger, EvidenceLedger) or not ledger.belongs_to_current_turn():
            raise ValueError("evidence requires the current turn's evidence ledger")
        if ledger.requester_user_id != requester_user_id:
            raise ValueError("evidence ledger is not bound to this requester")
        canonical = self.__consume_receipt(receipt, requester_user_id)

        def project_source(source: SourceEvidence) -> SourceEvidence:
            return ledger._admit(source)

        if canonical.tool_name == "web_search":
            if not isinstance(canonical.output, WebSearchRetrievalRecord):
                raise ValueError("web-search receipt has no provider-bound retrieval record")
            web_record = canonical.output
            digest = sha256(
                (
                    f"web_search\0{web_record.locator}\0{web_record.title}\0{web_record.excerpt}"
                    f"\0{canonical.retrieved_at.isoformat()}\0{canonical.request_id or ''}"
                ).encode()
            ).hexdigest()
            return project_source(
                SourceEvidence(
                    source_id=f"web_search:{digest}",
                    locator=web_record.locator,
                    title=web_record.title,
                    publisher=web_record.publisher
                    or urlparse(web_record.locator).hostname
                    or "unknown",
                    retrieved_at=canonical.retrieved_at,
                    excerpt=web_record.excerpt,
                    record_key=canonical.request_id or digest,
                    trust_level=TrustLevel.THIRD_PARTY,
                    verification_status=VerificationStatus.RETRIEVED,
                )
            )
        if canonical.tool_name == "weather_now":
            if not isinstance(canonical.output, WeatherRetrievalRecord):
                raise ValueError("weather receipt has no structured provider record")
            weather_record = canonical.output
            excerpt = (
                f"Weather in {weather_record.city}: {weather_record.description}, {weather_record.temp_f} F / "
                f"{weather_record.temp_c} C, humidity {weather_record.humidity}%, wind {weather_record.wind_mph} mph"
            )
            record_key = canonical.request_id or sha256(excerpt.encode()).hexdigest()
            return project_source(
                SourceEvidence(
                    source_id=f"weather_now:{record_key}",
                    locator=f"local:tool-receipt/weather_now/{record_key}",
                    title=f"OpenWeatherMap current weather for {weather_record.city}",
                    publisher="OpenWeatherMap",
                    retrieved_at=canonical.retrieved_at,
                    excerpt=excerpt,
                    record_key=record_key,
                    trust_level=TrustLevel.FIRST_PARTY,
                    verification_status=VerificationStatus.RETRIEVED,
                )
            )
        if canonical.tool_name == "private_document_search":
            if not isinstance(canonical.output, PrivateRetrievalRecord):
                raise ValueError("private receipt has no authorized retrieval record")
            private_record = canonical.output
            if requester_user_id != private_record.owner_user_id:
                raise ValueError("private retrieval receipt is not authorized for this requester")
            digest = sha256(
                (
                    f"private_document_search\0{private_record.locator}\0{private_record.title}\0{private_record.excerpt}"
                    f"\0{private_record.owner_user_id}\0{canonical.retrieved_at.isoformat()}"
                ).encode()
            ).hexdigest()
            return project_source(
                SourceEvidence(
                    source_id=f"private_document_search:{digest}",
                    locator=private_record.locator,
                    title=private_record.title,
                    publisher=private_record.publisher,
                    retrieved_at=canonical.retrieved_at,
                    excerpt=private_record.excerpt,
                    record_key=private_record.record_key or canonical.request_id or digest,
                    permissions=private_record.permissions,
                    trust_level=private_record.trust_level,
                    verification_status=private_record.verification_status,
                    owner_user_id=private_record.owner_user_id,
                    expose_locator=False,
                )
            )
        raise ValueError("evidence requires a supported canonical retrieval receipt")

    @staticmethod
    def format_tool_context(results: dict[str, Any]) -> str:
        """Format *results* dict as a context block for the LLM prompt.

        Returns an empty string when *results* is empty.
        """
        if not results:
            return ""
        lines = ["[Tool results:"]
        for name, value in results.items():
            lines.append(f"  {name}: {value}")
        lines.append("]")
        return "\n".join(lines)


# Capture the implementations before callers can construct a dispatcher.
_CANONICAL_DISPATCH_CODE = ToolDispatcher.dispatch.__code__
_CANONICAL_PROJECTION_CODE = ToolDispatcher.source_from_retrieval_receipt.__code__
