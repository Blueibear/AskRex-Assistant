"""Read a local model inventory for the Electron main process."""

from __future__ import annotations

import json
import sys

from rex.assistant_errors import ConfigurationError
from rex.local_model_http import loopback_model_url, model_names, read_local_model_metadata
from rex.ollama_local import local_ollama_url, read_local_ollama_models


def discover_local_models(provider: str, endpoint: str, *, use_ollama_cloud: bool) -> list[str]:
    if provider == "ollama":
        base = local_ollama_url(endpoint, use_cloud=use_ollama_cloud)
        return read_local_ollama_models(base)
    if provider == "lmstudio":
        try:
            base = loopback_model_url(endpoint)
        except ValueError:
            raise ConfigurationError("Local Only requires a loopback LM Studio URL.") from None
        payload = read_local_model_metadata(base, "/models", max_bytes=1024 * 1024)
        return model_names(payload.get("data"), "id")
    raise ConfigurationError("Unsupported model discovery provider")


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError
        provider = payload.get("provider")
        endpoint = payload.get("endpoint")
        if not isinstance(provider, str) or not isinstance(endpoint, str):
            raise ValueError
        models = discover_local_models(
            provider, endpoint, use_ollama_cloud=payload.get("useOllamaCloud") is not False
        )
        response = {"ok": True, "models": models}
    except ConfigurationError as exc:
        response = {"ok": False, "models": [], "error": str(exc)}
    except (OSError, ValueError):
        response = {"ok": False, "models": [], "error": "Local model inventory is unavailable."}
    sys.stdout.write(json.dumps(response))


if __name__ == "__main__":
    main()
