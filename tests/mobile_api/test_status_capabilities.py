"""Status, capabilities, and capability-privacy tests.

Matrix rows: FND-016, FND-017, CAP-001, CAP-009, CAP-010.
"""

from __future__ import annotations

import json

from flask import g

from rex.mobile_api.voice import TextToSpeechAdapter
from tests.mobile_api.conftest import auth_header, create_user, paired_login_tokens


class TestStatus:
    def test_status_is_minimal_and_public(self, client) -> None:
        response = client.get("/mobile/status")
        assert response.status_code == 200
        body = response.get_json()
        assert body["status"] == "ok"
        assert body["api_version"] == "1.0"
        assert body["server_version"]
        assert body["request_id"]
        assert set(body.keys()) == {
            "status",
            "api_version",
            "server_version",
            "request_id",
        }


class TestCapabilities:
    def test_capabilities_are_truthful(self, client) -> None:
        """CAP-001/CAP-010: implemented+available features true; the rest false.

        The test services inject available STT/TTS adapters and the
        validated WebSocket stack is installed, so the Session 2 features
        report true; unimplemented surfaces stay false.
        """
        response = client.get("/mobile/capabilities")
        assert response.status_code == 200
        body = response.get_json()
        assert body["api_version"] == "1.0"
        assert body["minimum_app_version"] == "0.1.0"
        features = body["features"]
        for name in (
            "authentication",
            "chat",
            "chat_streaming",
            "websocket_chat",
            "voice_upload",
            "tts",
            "attachments",
            "notifications",
            "approval_reviews",
        ):
            assert features[name] is True, name
        for name in (
            "live_voice",
            "approvals",
            "home_assistant",
        ):
            assert features[name] is False, name

    def test_capabilities_reflect_runtime_dependencies(self, client, fake_stt, fake_tts) -> None:
        """CAP-004/CAP-005: a missing runtime dependency turns a feature false."""
        fake_stt.available = False
        fake_tts.available = False
        features = client.get("/mobile/capabilities").get_json()["features"]
        assert features["voice_upload"] is False
        assert features["tts"] is False
        assert features["chat"] is True
        assert features["attachments"] is True

    def test_chat_and_websocket_require_runtime_and_registration(
        self, client, services, fake_chat_service
    ) -> None:
        fake_chat_service.available = False
        features = client.get("/mobile/capabilities").get_json()["features"]
        assert features["chat"] is False
        assert features["chat_streaming"] is False
        assert features["websocket_chat"] is False
        assert features["attachments"] is True

        fake_chat_service.available = True
        services.websocket_registered = False
        features = client.get("/mobile/capabilities").get_json()["features"]
        assert features["chat"] is True
        assert features["websocket_chat"] is False

    def test_capability_adapter_exception_fails_closed(self, client, fake_stt) -> None:
        def explode():
            raise RuntimeError("readiness probe failed")

        fake_stt.availability = explode
        features = client.get("/mobile/capabilities").get_json()["features"]
        assert features["voice_upload"] is False

    def test_tts_readiness_requires_configured_default_voice(self, monkeypatch) -> None:
        adapter = TextToSpeechAdapter(provider="edge-tts", default_voice="missing-voice")
        monkeypatch.setattr("rex.mobile_api.voice.find_spec", lambda _name: object())
        monkeypatch.setattr(adapter, "_list_voice_ids", lambda: ["available-voice"])
        assert adapter.availability()[0] is False

    def test_capabilities_expose_no_sensitive_data(self, client) -> None:
        """CAP-009: no paths, tokens, account IDs, usernames, or model paths."""
        response = client.get("/mobile/capabilities")
        body = response.get_json()
        assert set(body.keys()) == {
            "api_version",
            "minimum_app_version",
            "server_version",
            "features",
        }
        text = json.dumps(body)
        assert "\\\\" not in text  # no Windows paths
        assert "C:/" not in text and "C:\\" not in text
        assert "users.db" not in text
        assert "secret" not in text.lower()


class TestPrivateStatusDetail:
    _accept = {"Accept": "application/vnd.askrex.status-detail+json;version=1"}

    def _authorized_headers(self, client, username: str = "status-member") -> dict[str, str]:
        create_user(username, "pw-123456")
        tokens = paired_login_tokens(
            client,
            username,
            "pw-123456",
            scopes=["status.read"],
        )
        return {**auth_header(tokens["access_token"]), **self._accept}

    def test_detail_is_private_redacted_and_cache_protected(self, client) -> None:
        response = client.get("/mobile/status/detail", headers=self._authorized_headers(client))
        assert response.status_code == 200
        assert response.content_type == "application/vnd.askrex.status-detail+json;version=1"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Vary"] == "Authorization"
        body = response.get_json()
        assert set(body) == {"contract_version", "request_id", "health"}
        assert body["contract_version"] == "1.0"
        assert body["request_id"]
        assert body["health"] == {
            "status": "ok",
            "checked_at": body["health"]["checked_at"],
            "retryable": False,
        }
        assert body["health"]["checked_at"].endswith("+00:00")
        text = json.dumps(body).lower()
        for private_marker in ("user", "role", "device", "grant", "token", "path", "secret"):
            assert private_marker not in text

    def test_detail_rejects_missing_invalid_or_unpaired_authentication(self, client) -> None:
        create_user("bootstrap-status", "pw-123456")
        from tests.mobile_api.conftest import login_tokens

        unpaired = login_tokens(client, "bootstrap-status", "pw-123456")
        for headers in (
            self._accept,
            {**auth_header("not-a-token"), **self._accept},
            {**auth_header(unpaired["access_token"]), **self._accept},
        ):
            response = client.get("/mobile/status/detail", headers=headers)
            assert response.status_code == 401
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers["Vary"] == "Authorization"
            assert response.get_json()["error"]["retryable"] is False
            assert response.get_json()["error"]["request_id"]

    def test_detail_denies_paired_admin_without_status_scope(self, client) -> None:
        create_user("admin-no-status", "pw-123456", admin=True)
        tokens = paired_login_tokens(
            client,
            "admin-no-status",
            "pw-123456",
            scopes=["chat.send"],
        )
        response = client.get(
            "/mobile/status/detail",
            headers={**auth_header(tokens["access_token"]), **self._accept},
        )
        assert response.status_code == 403
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Vary"] == "Authorization"
        error = response.get_json()["error"]
        assert error["retryable"] is False
        assert error["request_id"]
        assert "admin" not in json.dumps(error).lower()

    def test_detail_ignores_client_supplied_identity_and_role_query_values(self, client) -> None:
        response = client.get(
            "/mobile/status/detail?user_id=another-user&role=admin&scope=status.read",
            headers=self._authorized_headers(client),
        )
        assert response.status_code == 200
        assert set(response.get_json()) == {"contract_version", "request_id", "health"}

    def test_detail_defaults_to_v1_only_when_accept_is_omitted(self, client) -> None:
        headers = self._authorized_headers(client)
        del headers["Accept"]
        response = client.get("/mobile/status/detail", headers=headers)
        assert response.status_code == 200
        assert response.get_json()["contract_version"] == "1.0"

    def test_detail_rejects_unknown_contract_major(self, client) -> None:
        headers = self._authorized_headers(client)
        headers["Accept"] = "application/vnd.askrex.status-detail+json;version=2"
        response = client.get("/mobile/status/detail", headers=headers)
        assert response.status_code == 406
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Vary"] == "Authorization"
        assert response.get_json()["error"] == {
            "code": "UNSUPPORTED_API_VERSION",
            "message": "The requested detailed status contract is not supported.",
            "retryable": False,
            "request_id": response.get_json()["error"]["request_id"],
        }

    def test_detail_returns_redacted_unavailable_observation(
        self, client, fake_chat_service
    ) -> None:
        fake_chat_service.available = False
        response = client.get("/mobile/status/detail", headers=self._authorized_headers(client))
        assert response.status_code == 200
        assert response.get_json()["health"]["status"] == "unavailable"
        assert response.get_json()["health"]["retryable"] is False

    def test_detail_withholds_an_observation_if_the_session_ends_during_the_probe(
        self, client, services, fake_chat_service, monkeypatch
    ) -> None:
        headers = self._authorized_headers(client)

        def revoke_during_probe():
            services.session_store.revoke_session(g.mobile_principal.session_id, "logout")
            return True, None

        monkeypatch.setattr(fake_chat_service, "availability", revoke_during_probe)
        response = client.get("/mobile/status/detail", headers=headers)
        assert response.status_code == 401
        assert response.headers["Cache-Control"] == "no-store"
        assert set(response.get_json()) == {"error"}
        assert response.get_json()["error"]["retryable"] is False

    def test_detail_probe_failure_is_retryable_canonical_503(
        self, client, fake_chat_service
    ) -> None:
        def fail_probe():
            raise RuntimeError("C:/private/path with secret")

        fake_chat_service.availability = fail_probe
        response = client.get("/mobile/status/detail", headers=self._authorized_headers(client))
        assert response.status_code == 503
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Vary"] == "Authorization"
        assert response.get_json()["error"] == {
            "code": "BACKEND_UNAVAILABLE",
            "message": "Detailed status is temporarily unavailable.",
            "retryable": True,
            "request_id": response.get_json()["error"]["request_id"],
        }
