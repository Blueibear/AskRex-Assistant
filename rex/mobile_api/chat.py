"""Canonical Assistant adapter for the mobile gateway (issue #323, Session 2).

``MobileChatService`` is the only place mobile transports touch the Rex
runtime.  It:

- lazily builds one process-level *unbound* ``Assistant`` (issue #303: no
  implicit identity; construction performs no user-scoped reads/writes);
- passes the validated request identity explicitly as ``active_user_id`` to
  ``Assistant.generate_reply()`` / ``Assistant.stream_reply()`` on every
  call — it never mutates a shared current user;
- never calls ``LanguageModel`` directly (the GUI direct-LLM helper is an
  explicitly documented anti-pattern for this gateway);
- translates runtime failures into truthful structured errors
  (``BACKEND_UNAVAILABLE``) — never a mock reply.

Ordinary conversational output is ``completed``; ``verified`` is reserved
for real completion evidence, which this adapter never fabricates.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from collections.abc import Callable, Generator
from contextvars import copy_context
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from rex.mobile_api import errors as merr
from rex.mobile_api.errors import MobileApiError
from rex.runtime.status import StatusSink, TurnStatusProjector

logger = logging.getLogger(__name__)

# Canonical completion status for a normal conversational reply.
STATUS_COMPLETED = "completed"


def _default_assistant_factory() -> Any:
    """Build the canonical unbound Assistant (no implicit identity)."""
    from rex.assistant import Assistant  # noqa: PLC0415 - heavy import on demand

    return Assistant()


def _strong_auth_required(exc: Any) -> MobileApiError:
    details = None
    if exc.challenge is not None and exc.action_name is not None and exc.action is not None:
        from rex.mobile_api.strong_auth import public_challenge_payload  # noqa: PLC0415

        details = {
            "strong_auth": {
                "challenge": public_challenge_payload(exc.challenge),
                "action": {
                    "action_name": exc.action_name,
                    "payload": exc.action,
                },
                "execute": {
                    "method": "POST",
                    "path": "/mobile/home/command",
                    "approval_field": "strong_auth_approval_id",
                },
            }
        }
    return MobileApiError(
        merr.STRONG_AUTH_REQUIRED,
        "Strong authentication is required for the requested action.",
        403,
        details=details,
    )


def _backend_unavailable(exc: Exception) -> MobileApiError:
    # The client receives a generic truthful failure; details go to the
    # server log only (never a mock reply, never internal text on the wire).
    return MobileApiError(
        merr.BACKEND_UNAVAILABLE,
        "Rex is temporarily unavailable.",
        503,
        retryable=True,
    )


def _supports_keyword(callable_obj: Any, keyword: str) -> bool:
    """Return whether a callable accepts an explicit keyword or arbitrary kwargs."""
    try:
        params = inspect.signature(callable_obj).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD or param.name == keyword for param in params
    )


class MobileChatService:
    """Thread-safe adapter from mobile transports to the canonical Assistant."""

    def __init__(self, assistant_factory: Callable[[], Any] | None = None) -> None:
        self._assistant_factory = assistant_factory or _default_assistant_factory
        self._assistant: Any = None
        self._init_lock = threading.Lock()

    def availability(self) -> tuple[bool, str]:
        """Check configured LLM prerequisites without loading a model or making a request."""
        try:
            from rex.config import settings  # noqa: PLC0415

            provider = str(settings.llm_provider).strip().lower()
            model = str(settings.llm_model or "").strip()
            if not model:
                return False, "no LLM model configured"
            if provider == "openai":
                ready = (
                    find_spec("openai") is not None
                    and bool(settings.openai_api_key)
                    and bool(settings.openai_model)
                )
                return (ready, "ok" if ready else "OpenAI is not fully configured")
            if provider == "anthropic":
                ready = (
                    find_spec("anthropic") is not None
                    and bool(settings.anthropic_api_key)
                    and bool(settings.anthropic_model)
                )
                return (ready, "ok" if ready else "Anthropic is not fully configured")
            if provider == "ollama":
                # A configured URL/package cannot prove that the requested local model exists.
                return False, "Ollama model readiness is not locally proven"
            if provider == "transformers":
                if find_spec("torch") is None or find_spec("transformers") is None:
                    return False, "transformers runtime is not installed"
                path = Path(model)
                if path.exists():
                    return True, "ok"
                try:
                    from transformers.utils.hub import try_to_load_from_cache  # noqa: PLC0415

                    cached = try_to_load_from_cache(model, "config.json")
                    ready = isinstance(cached, str) and Path(cached).is_file()
                    return (ready, "ok" if ready else "transformers model is not cached")
                except Exception:
                    return False, "transformers model readiness check failed"
            if provider == "echo":
                return True, "ok"
            return False, f"unsupported LLM provider '{provider}'"
        except Exception:
            return False, "LLM configuration is unavailable"

    def _get_assistant(self) -> Any:
        if self._assistant is not None:
            return self._assistant
        with self._init_lock:
            if self._assistant is None:
                try:
                    self._assistant = self._assistant_factory()
                except Exception as exc:
                    logger.error("Mobile chat Assistant initialization failed: %s", exc)
                    raise _backend_unavailable(exc) from exc
        return self._assistant

    def generate(
        self,
        message: str,
        *,
        user_id: str,
        device_id: str | None = None,
        voice_mode: bool = False,
        capability_scopes: frozenset[str] | None = None,
        capability_permissions: frozenset[str] | None = None,
        authorization_check: Callable[[], None] | None = None,
        strong_auth_authority: Any | None = None,
        strong_auth_principal: Any | None = None,
        strong_auth_approval_id: str | None = None,
        status_observer: StatusSink | None = None,
    ) -> str:
        """Return one complete reply under the server-derived mobile grant."""
        from rex.mobile_api.action_context import (  # noqa: PLC0415
            MobileActionDeniedError,
            MobileStrongAuthRequiredError,
            mobile_action_context,
        )
        from rex.runtime.invocation import turn_invocation  # noqa: PLC0415
        from rex.runtime.turn import TurnSource  # noqa: PLC0415

        assistant = self._get_assistant()
        event_observer = TurnStatusProjector(status_observer).observe if status_observer else None
        try:
            with (
                mobile_action_context(
                    capability_scopes or frozenset(),
                    permissions=capability_permissions or frozenset(),
                    revalidate=authorization_check,
                    strong_auth_authority=strong_auth_authority,
                    strong_auth_principal=strong_auth_principal,
                    strong_auth_approval_id=strong_auth_approval_id,
                ),
                turn_invocation(TurnSource.MOBILE, device_id=device_id),
            ):
                reply_kwargs: dict[str, Any] = {
                    "voice_mode": voice_mode,
                    "active_user_id": user_id,
                }
                if event_observer is not None and _supports_keyword(
                    assistant.generate_reply, "event_observer"
                ):
                    reply_kwargs["event_observer"] = event_observer
                return str(asyncio.run(assistant.generate_reply(message, **reply_kwargs)))
        except MobileApiError:
            raise
        except MobileStrongAuthRequiredError as exc:
            raise _strong_auth_required(exc) from exc
        except MobileActionDeniedError as exc:
            raise MobileApiError(
                "FORBIDDEN",
                "This paired device is not authorized for the requested action.",
                403,
            ) from exc
        except Exception as exc:
            logger.error("Mobile chat generate_reply failed: %s", type(exc).__name__)
            raise _backend_unavailable(exc) from exc

    def stream(
        self,
        message: str,
        *,
        user_id: str,
        device_id: str | None = None,
        capability_scopes: frozenset[str] | None = None,
        capability_permissions: frozenset[str] | None = None,
        authorization_check: Callable[[], None] | None = None,
        strong_auth_authority: Any | None = None,
        strong_auth_principal: Any | None = None,
        strong_auth_approval_id: str | None = None,
        status_observer: StatusSink | None = None,
    ) -> Generator[str, None, None]:
        """Yield reply chunks for ``user_id`` via ``Assistant.stream_reply()``.

        Bridges the async generator onto a private event loop owned by the
        calling (request) thread.  Any runtime failure surfaces as a
        structured ``BACKEND_UNAVAILABLE`` error for the transport to emit
        as a terminal error event.
        """
        from rex.mobile_api.action_context import (  # noqa: PLC0415
            MobileActionDeniedError,
            MobileStrongAuthRequiredError,
            mobile_action_context,
        )
        from rex.runtime.invocation import turn_invocation  # noqa: PLC0415
        from rex.runtime.turn import TurnSource  # noqa: PLC0415

        assistant = self._get_assistant()
        event_observer = TurnStatusProjector(status_observer).observe if status_observer else None
        with (
            mobile_action_context(
                capability_scopes or frozenset(),
                permissions=capability_permissions or frozenset(),
                revalidate=authorization_check,
                strong_auth_authority=strong_auth_authority,
                strong_auth_principal=strong_auth_principal,
                strong_auth_approval_id=strong_auth_approval_id,
            ),
            turn_invocation(TurnSource.MOBILE, device_id=device_id),
        ):
            stream_context = copy_context()
        stream_kwargs: dict[str, Any] = {"active_user_id": user_id}
        if event_observer is not None and _supports_keyword(
            assistant.stream_reply, "event_observer"
        ):
            stream_kwargs["event_observer"] = event_observer
        agen = assistant.stream_reply(message, **stream_kwargs)

        async def next_chunk() -> Any:
            return await agen.__anext__()

        async def close_stream() -> None:
            await agen.aclose()

        # Runner closes pending tasks and drains the loop's default executor.
        # Keep the same action context for iteration and generator cleanup.
        with asyncio.Runner() as runner:
            try:
                while True:
                    chunk = runner.run(next_chunk(), context=stream_context)
                    if chunk:
                        yield str(chunk)
            except StopAsyncIteration:
                pass
            except MobileApiError:
                raise
            except MobileStrongAuthRequiredError as exc:
                raise _strong_auth_required(exc) from exc
            except MobileActionDeniedError as exc:
                raise MobileApiError(
                    "FORBIDDEN",
                    "This paired device is not authorized for the requested action.",
                    403,
                ) from exc
            except Exception as exc:
                logger.error("Mobile chat stream_reply failed: %s", type(exc).__name__)
                raise _backend_unavailable(exc) from exc
            finally:
                try:
                    runner.run(close_stream(), context=stream_context)
                except Exception as exc:  # pragma: no cover - close-time cleanup
                    logger.debug("Mobile chat stream close failed: %s", type(exc).__name__)


__all__ = ["STATUS_COMPLETED", "MobileChatService"]
