"""Direct, bounded metadata reads for owner-controlled local model servers."""

from __future__ import annotations

import json
import urllib.request
from ipaddress import ip_address
from urllib.parse import urlsplit


def loopback_model_url(base_url: str) -> str:
    if any(ord(character) < 33 for character in base_url) or any(
        character in base_url for character in "?#\\"
    ):
        raise ValueError("Invalid local model endpoint.")
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or parsed.username is not None:
        raise ValueError("Invalid local model endpoint.")
    host = parsed.hostname
    if host == "localhost":
        host = "127.0.0.1"
    if not host or "%" in host or not ip_address(host).is_loopback:
        raise ValueError("Invalid local model endpoint.")
    authority = f"[{host}]" if ":" in host else host
    port = parsed.port
    if port is not None:
        authority = f"{authority}:{port}"
    return f"{parsed.scheme}://{authority}{parsed.path.rstrip('/')}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> None:
        return None


def read_local_model_metadata(base_url: str, path: str, *, max_bytes: int) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(f"{base_url}{path}", headers={"Accept": "application/json"})
    with opener.open(request, timeout=5) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Local model metadata exceeded its size limit.")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Invalid local model metadata.")
    return value


def model_names(rows: object, field: str) -> list[str]:
    if not isinstance(rows, list):
        raise ValueError("Invalid local model list.")
    names: dict[str, None] = {}
    for row in rows:
        name = row.get(field) if isinstance(row, dict) else None
        if isinstance(name, str) and name.strip():
            names[name.strip()] = None
    return list(names)
