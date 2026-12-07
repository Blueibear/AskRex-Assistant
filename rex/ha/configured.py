"""Home Assistant connection snapshots shared by desktop and Core."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import requests

from rex.ha.mutation_service import HAMutationService

if TYPE_CHECKING:
    from rex.config import AppConfig


class RequestsHAClient:
    def __init__(self, base_url: str, token: str, *, timeout: float, verify_ssl: bool) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self._timeout = timeout
        self._verify_ssl = verify_ssl

    @staticmethod
    def _check_status(response: requests.Response) -> None:
        if 300 <= response.status_code < 400:
            raise requests.HTTPError("Home Assistant redirected the request")
        response.raise_for_status()

    def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        response = requests.post(
            f"{self._base_url}/api/services/{domain}/{service}",
            headers=self._headers,
            json=data,
            timeout=self._timeout,
            verify=self._verify_ssl,
            allow_redirects=False,
        )
        self._check_status(response)

    def get_state(self, entity_id: str) -> dict[str, Any] | None:
        response = requests.get(
            f"{self._base_url}/api/states/{entity_id}",
            headers=self._headers,
            timeout=self._timeout,
            verify=self._verify_ssl,
            allow_redirects=False,
        )
        if response.status_code == 404:
            return None
        self._check_status(response)
        value = response.json()
        if (
            not isinstance(value, dict)
            or value.get("entity_id") != entity_id
            or not isinstance(value.get("state"), str)
        ):
            return None
        return value


@dataclass(frozen=True, slots=True)
class HAConnection:
    base_url: str = field(repr=False)
    token: str = field(repr=False)
    timeout: float
    verify_ssl: bool

    @classmethod
    def from_settings(cls, settings: AppConfig) -> HAConnection:
        base_url = (settings.ha_base_url or "").rstrip("/")
        token = settings.ha_token
        if not base_url or not token:
            raise RuntimeError("Home Assistant is not configured")
        return cls(base_url, token, settings.ha_timeout, settings.ha_verify_ssl)

    @classmethod
    def read_current(cls) -> HAConnection | None:
        from rex.config import load_config

        settings = load_config(reload=True)
        if not settings.ha_base_url or not settings.ha_token:
            return None
        return cls.from_settings(settings)

    def digest(self) -> str:
        payload = json.dumps(
            ["askrex-home-assistant-connection/v1", self.base_url, self.verify_ssl],
            separators=(",", ":"),
        ).encode("ascii")
        return hmac.new(self.token.encode(), payload, hashlib.sha256).hexdigest()

    def client(self) -> RequestsHAClient:
        return RequestsHAClient(
            self.base_url, self.token, timeout=self.timeout, verify_ssl=self.verify_ssl
        )

    def mutation_service(self, *, expected_connection: str | None = None) -> HAMutationService:
        if expected_connection is not None and not hmac.compare_digest(
            expected_connection, self.digest()
        ):
            raise PermissionError("The reviewed Home Assistant connection is no longer current")
        secret = hashlib.sha256(f"askrex-ha-confirmation:{self.token}".encode()).digest()
        return HAMutationService(self.client(), confirmation_secret=secret)
