"""Transport and daemon preflight for Ollama in Local Only mode."""

from __future__ import annotations

from urllib.parse import urlsplit

from rex.assistant_errors import ConfigurationError
from rex.local_model_http import loopback_model_url, model_names, read_local_model_metadata


def local_ollama_url(base_url: str, *, use_cloud: bool) -> str:
    if use_cloud:
        raise ConfigurationError("Local Only requires disabling the Ollama Cloud provider.")
    try:
        url = loopback_model_url(base_url)
        if urlsplit(url).path:
            raise ValueError
        return url
    except ValueError:
        raise ConfigurationError("Local Only requires a loopback Ollama URL.") from None


def is_ollama_cloud_model(model: str) -> bool:
    return model.lower().endswith((":cloud", "-cloud"))


def require_ollama_cloud_disabled(base_url: str) -> None:
    try:
        cloud = read_local_model_metadata(base_url, "/api/status", max_bytes=4096).get("cloud")
        if isinstance(cloud, dict) and cloud.get("disabled") is True:
            return
    except (OSError, ValueError):
        pass
    raise ConfigurationError("Local Only requires an Ollama server reporting cloud disabled.")


def read_local_ollama_models(base_url: str) -> list[str]:
    require_ollama_cloud_disabled(base_url)
    data = read_local_model_metadata(base_url, "/api/tags", max_bytes=1024 * 1024)
    return [
        name for name in model_names(data.get("models"), "name") if not is_ollama_cloud_model(name)
    ]
