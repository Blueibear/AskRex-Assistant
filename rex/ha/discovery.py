"""Home Assistant device discovery via the /api/states endpoint.

Fetches all entities from a running Home Assistant instance and returns
them as plain dicts.  Results are cached in-process for a configurable
number of seconds (default 300 s / 5 min) so repeated calls within one
session do not hammer the HA API.

If HA is not configured (``ha_base_url`` or ``ha_token`` not set), the
module returns an empty list and logs a warning so the rest of the system
degrades gracefully.
"""

from __future__ import annotations

import json
import logging
import ssl
import time
from pathlib import Path
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default config paths
# ---------------------------------------------------------------------------

_DEFAULT_ALIASES_PATH = Path("config/device_aliases.json")
_DEFAULT_IGNORE_PATH = Path("config/device_ignore.json")

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

DeviceInfo = dict  # {entity_id, friendly_name, domain, state}

# ---------------------------------------------------------------------------
# Module-level cache
# ---------------------------------------------------------------------------

_CACHE_TTL_DEFAULT: float = 300.0  # 5 minutes

_cache_entries: list[DeviceInfo] = []
_cache_timestamp: float = 0.0
_cache_ttl: float = _CACHE_TTL_DEFAULT


def set_cache_ttl(seconds: float) -> None:
    """Override the cache TTL (useful for tests or runtime reconfiguration).

    Args:
        seconds: New TTL in seconds.  Pass ``0`` to disable caching.
    """
    global _cache_ttl
    _cache_ttl = seconds


def _cache_is_valid() -> bool:
    if _cache_ttl <= 0:
        return False
    return bool(_cache_entries) and (time.monotonic() - _cache_timestamp) < _cache_ttl


def _set_cache(entries: list[DeviceInfo]) -> None:
    global _cache_entries, _cache_timestamp
    _cache_entries = entries
    _cache_timestamp = time.monotonic()


def clear_cache() -> None:
    """Invalidate the discovery cache (useful for tests)."""
    global _cache_entries, _cache_timestamp
    _cache_entries = []
    _cache_timestamp = 0.0


# ---------------------------------------------------------------------------
# HA API helpers
# ---------------------------------------------------------------------------


class _RejectRedirect(HTTPRedirectHandler):
    """Home Assistant inventory is trusted only at the configured endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl) -> None:
        return None


def _fetch_states(base_url: str, token: str, verify_ssl: bool, timeout: float) -> list[dict]:
    """Read a list of states from the configured Home Assistant API."""
    url = base_url.rstrip("/") + "/api/states"
    request = Request(url, headers={"Accept": "application/json"}, method="GET")
    request.add_unredirected_header("Authorization", f"Bearer {token}")

    ssl_context = ssl.create_default_context()
    if not verify_ssl:
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE

    opener = build_opener(HTTPSHandler(context=ssl_context), _RejectRedirect())
    with opener.open(request, timeout=timeout) as response:
        states = json.load(response)
    if not isinstance(states, list) or any(
        not isinstance(state, dict)
        or not isinstance(state.get("entity_id"), str)
        or not isinstance(state.get("attributes"), dict)
        or not isinstance(state.get("state"), str)
        for state in states
    ):
        raise ValueError("Home Assistant returned an invalid state inventory")
    return states


def _parse_entity(raw: dict) -> DeviceInfo:
    """Convert a raw HA state dict to our canonical DeviceInfo shape."""
    entity_id: str = raw.get("entity_id", "")
    domain: str = entity_id.split(".")[0] if "." in entity_id else ""
    attributes: dict = raw.get("attributes", {})
    friendly_name: str = attributes.get("friendly_name", entity_id)
    state: str = str(raw.get("state", "unknown"))
    return {
        "entity_id": entity_id,
        "friendly_name": friendly_name,
        "domain": domain,
        "state": state,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def read_devices(
    base_url: str,
    token: str,
    *,
    verify_ssl: bool = True,
    timeout: float = 10.0,
) -> list[DeviceInfo]:
    """Read current devices, propagating failures and bypassing the discovery cache."""
    return [
        _parse_entity(state)
        for state in _fetch_states(base_url, token, verify_ssl=verify_ssl, timeout=timeout)
    ]


def discover_devices(
    base_url: str | None = None,
    token: str | None = None,
    *,
    verify_ssl: bool = True,
    timeout: float = 10.0,
    cache_ttl: float | None = None,
) -> list[DeviceInfo]:
    """Return all HA entities as a list of :data:`DeviceInfo` dicts.

    Results are cached for *cache_ttl* seconds (default ``_CACHE_TTL_DEFAULT``).
    If HA is not configured, returns ``[]`` and logs a warning.

    Args:
        base_url: Base URL of the Home Assistant instance.  Falls back to
            the global module cache if already populated.
        token: Long-lived access token.
        verify_ssl: Whether to verify the HA server's TLS certificate.
        timeout: HTTP request timeout in seconds.
        cache_ttl: Override the module-level TTL for this call only.
            ``None`` uses the current module TTL.

    Returns:
        List of dicts with keys ``entity_id``, ``friendly_name``,
        ``domain``, and ``state``.
    """
    if cache_ttl is not None:
        set_cache_ttl(cache_ttl)

    if _cache_is_valid():
        logger.debug("HA discovery: returning %d cached entities", len(_cache_entries))
        return list(_cache_entries)

    if not base_url or not token:
        logger.warning(
            "HA discovery: Home Assistant not configured "
            "(set ha_base_url and HA_TOKEN); returning empty list"
        )
        return []

    try:
        entries = read_devices(base_url, token, verify_ssl=verify_ssl, timeout=timeout)
    except Exception as exc:
        logger.error("HA discovery: failed to fetch /api/states (%s)", type(exc).__name__)
        return []

    _set_cache(entries)
    logger.info(
        "HA discovery: found %d entities",
        len(entries),
        extra={"event": "ha_discovery_complete"},
    )
    return list(entries)


# ---------------------------------------------------------------------------
# Device approval / ignore
# ---------------------------------------------------------------------------


def approve_device(
    entity_id: str,
    alias: str,
    aliases_path: Path | str | None = None,
) -> None:
    """Add *entity_id* to the device aliases file under the given *alias*.

    The alias is stored lower-cased so :class:`~rex.ha.device_aliases.AliasResolver`
    can find it without extra normalisation.

    Args:
        entity_id: The Home Assistant entity ID (e.g. ``light.bedroom_main``).
        alias: Human-readable name (e.g. ``bedroom light``).
        aliases_path: Override the path to ``device_aliases.json``.
    """
    path = Path(aliases_path) if aliases_path is not None else _DEFAULT_ALIASES_PATH
    data: dict = {"aliases": {}, "synonyms": {}}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("approve_device: failed to read %s: %s", path, exc)

    data.setdefault("aliases", {})
    data["aliases"][alias.lower()] = entity_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    logger.info("approve_device: approved %s as %r", entity_id, alias)


def ignore_device(
    entity_id: str,
    ignore_path: Path | str | None = None,
) -> None:
    """Add *entity_id* to the device ignore list.

    The ignore list is stored as a JSON object with an ``"ignored"`` list.

    Args:
        entity_id: The Home Assistant entity ID to ignore.
        ignore_path: Override the path to ``device_ignore.json``.
    """
    path = Path(ignore_path) if ignore_path is not None else _DEFAULT_IGNORE_PATH
    data: dict = {"ignored": []}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("ignore_device: failed to read %s: %s", path, exc)

    data.setdefault("ignored", [])
    if entity_id not in data["ignored"]:
        data["ignored"].append(entity_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    logger.info("ignore_device: ignored %s", entity_id)


def load_ignored_devices(ignore_path: Path | str | None = None) -> list[str]:
    """Return the list of ignored entity IDs from *device_ignore.json*.

    Returns an empty list if the file does not exist or cannot be parsed.
    """
    path = Path(ignore_path) if ignore_path is not None else _DEFAULT_IGNORE_PATH
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return list(data.get("ignored", []))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("load_ignored_devices: failed to read %s: %s", path, exc)
        return []
