from __future__ import annotations

import json
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from bridge.rex_local_model_discovery_bridge import discover_local_models
from rex.assistant_errors import ConfigurationError
from rex.config import AppConfig
from rex.llm_client import LanguageModel
from rex.model_router import ModelRouter


@pytest.mark.parametrize(
    ("provider", "endpoint", "cloud", "message"),
    [
        ("ollama", "https://example.invalid", False, "loopback Ollama"),
        ("ollama", "http://localhost:11434", True, "Ollama Cloud provider"),
        ("lmstudio", "https://example.invalid/v1", False, "loopback LM Studio"),
        pytest.param(
            "lmstudio",
            "http://user@localhost:1234/v1",
            False,
            "loopback LM Studio",
            id="username-only",
        ),
        pytest.param(
            "lmstudio",
            f"http://user:{uuid4().hex}@localhost:1234/v1",
            False,
            "loopback LM Studio",
            id="ephemeral-userinfo",
        ),
    ],
)
def test_desktop_local_discovery_rejects_unsafe_configuration(
    monkeypatch, provider, endpoint, cloud, message
):
    opener = Mock()
    monkeypatch.setattr("urllib.request.build_opener", Mock(return_value=opener))
    with pytest.raises(ConfigurationError, match=message):
        discover_local_models(provider, endpoint, use_ollama_cloud=cloud)
    opener.open.assert_not_called()


def test_desktop_ollama_inventory_refuses_unknown_cloud_status_then_recovers(monkeypatch):
    responses = iter(
        [
            {"cloud": {"disabled": "true"}},
            {"cloud": {"disabled": True}},
            {"models": [{"name": "qwen:latest"}, {"name": "glm:cloud"}, {"name": "glm-cloud"}]},
        ]
    )
    opener = Mock()
    opener.open.side_effect = lambda *_args, **_kwargs: BytesIO(
        json.dumps(next(responses)).encode()
    )
    monkeypatch.setattr("urllib.request.build_opener", Mock(return_value=opener))
    with pytest.raises(ConfigurationError, match="cloud disabled"):
        discover_local_models("ollama", "http://localhost:11434", use_ollama_cloud=False)
    assert discover_local_models("ollama", "http://localhost:11434", use_ollama_cloud=False) == [
        "qwen:latest"
    ]
    assert [call.args[0].full_url for call in opener.open.call_args_list] == [
        "http://127.0.0.1:11434/api/status",
        "http://127.0.0.1:11434/api/status",
        "http://127.0.0.1:11434/api/tags",
    ]


def test_desktop_lmstudio_inventory_uses_the_loopback_api_prefix(monkeypatch):
    opener = Mock()
    opener.open.return_value = BytesIO(b'{"data": [{"id":"synthetic/model"}]}')
    monkeypatch.setattr("urllib.request.build_opener", Mock(return_value=opener))
    assert discover_local_models(
        "lmstudio", "http://localhost:1234/v1/", use_ollama_cloud=False
    ) == ["synthetic/model"]
    request = opener.open.call_args.args[0]
    assert request.full_url == "http://127.0.0.1:1234/v1/models"
    assert request.get_method() == "GET"
    assert not request.has_header("Authorization")


@pytest.mark.parametrize(
    ("base_url", "cloud"),
    [("https://example.invalid", False), ("http://localhost:11434", True)],
)
def test_local_only_rejects_nonlocal_ollama_before_sdk_setup(monkeypatch, base_url, cloud):
    sdk = Mock()
    monkeypatch.setitem(sys.modules, "ollama", sdk)
    monkeypatch.setattr("rex.llm_client.OLLAMA_AVAILABLE", True)
    config = AppConfig(
        llm_provider="ollama",
        llm_model="llama3",
        llm_routing_mode="local_only",
        ollama_base_url=base_url,
        ollama_use_cloud=cloud,
    )

    with pytest.raises(ConfigurationError, match="Local Only"):
        LanguageModel(config)
    sdk.Client.assert_not_called()


def test_local_only_skips_remote_inventory(monkeypatch):
    legacy_open = Mock()
    monkeypatch.setattr("urllib.request.urlopen", legacy_open)
    router = ModelRouter(
        "https://example.invalid",
        SimpleNamespace(default="llama3"),
        routing_mode="local_only",
        provider="ollama",
    )
    assert router._refresh_thread is None
    legacy_open.assert_not_called()


def test_local_only_inventory_rechecks_daemon_policy(monkeypatch):
    responses = iter(
        [
            {"cloud": {"disabled": "true"}},
            {"cloud": {"disabled": True}},
            {"models": [{"name": "llama3:latest"}, {"name": "other:cloud"}]},
            {"cloud": {"disabled": False}},
        ]
    )
    opener = Mock()
    opener.open.side_effect = lambda *_args, **_kwargs: BytesIO(
        json.dumps(next(responses)).encode()
    )
    monkeypatch.setattr("urllib.request.build_opener", Mock(return_value=opener))
    monkeypatch.setattr(ModelRouter, "_start_refresh_thread", Mock())

    router = ModelRouter(routing_mode="local_only", provider="ollama")
    assert not router._is_available("llama3")
    router._fetch_ollama_models()
    assert router._is_available("llama3")
    assert not router._is_available("llama3:cloud")
    assert not router._is_available("other:cloud")
    router._fetch_ollama_models()
    assert not router._is_available("llama3")
    assert [call.args[0].full_url.rsplit("/", 1)[-1] for call in opener.open.call_args_list] == [
        "status",
        "status",
        "tags",
        "status",
    ]


def test_local_only_checks_cloud_status_on_each_request(monkeypatch):
    sdk = Mock()
    sdk.Client.return_value.chat.side_effect = [
        {"message": {"content": "local reply"}},
        iter([{"message": {"content": "recovered"}}]),
    ]
    monkeypatch.setitem(sys.modules, "ollama", sdk)
    monkeypatch.setattr("rex.llm_client.OLLAMA_AVAILABLE", True)
    statuses = iter([True, False, True])
    opener = Mock()
    opener.open.side_effect = lambda *_args, **_kwargs: BytesIO(
        json.dumps({"cloud": {"disabled": next(statuses)}}).encode()
    )
    monkeypatch.setattr("urllib.request.build_opener", Mock(return_value=opener))
    model = LanguageModel(
        AppConfig(llm_provider="ollama", llm_model="llama3", llm_routing_mode="local_only")
    )

    assert model.generate("synthetic prompt") == "local reply"
    token = model.set_request_model("llama3:alternate")
    try:
        with pytest.raises(ConfigurationError, match="cloud disabled"):
            list(model.stream("synthetic prompt"))
        assert sdk.Client.return_value.chat.call_count == 1
        assert list(model.stream("synthetic prompt")) == ["recovered"]
        assert sdk.Client.return_value.chat.call_args.kwargs["model"] == "llama3:alternate"
    finally:
        model.reset_request_model(token)
    assert [call.args[0].full_url for call in opener.open.call_args_list] == [
        "http://127.0.0.1:11434/api/status"
    ] * 3
    assert sdk.Client.call_args.kwargs["follow_redirects"] is False
    assert sdk.Client.call_args.kwargs["trust_env"] is False
    headers = {"Authorization": "synthetic", "Accept": "application/json"}
    sdk.Client.call_args.kwargs["event_hooks"]["request"][0](SimpleNamespace(headers=headers))
    assert headers == {"Accept": "application/json"}


def test_local_only_reports_missing_asset_without_provider_error_text(monkeypatch):
    missing = RuntimeError("synthetic provider response containing private content")
    missing.status_code = 404  # type: ignore[attr-defined]
    sdk = Mock()
    sdk.Client.return_value.chat.side_effect = missing
    monkeypatch.setitem(sys.modules, "ollama", sdk)
    monkeypatch.setattr("rex.llm_client.OLLAMA_AVAILABLE", True)
    monkeypatch.setattr("rex.llm_client.require_ollama_cloud_disabled", Mock())
    model = LanguageModel(
        AppConfig(llm_provider="ollama", llm_model="llama3", llm_routing_mode="local_only")
    )
    with pytest.raises(
        ConfigurationError, match=r"^The requested Ollama model is missing locally\.$"
    ):
        model.generate("synthetic prompt")
    assert sdk.Client.return_value.chat.call_count == 1
