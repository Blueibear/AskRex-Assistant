"""Current admission for the background microphone."""

from __future__ import annotations

from rex.background.paths import BackgroundPaths
from rex.config_manager import read_config_snapshot


def background_voice_enabled(paths: BackgroundPaths) -> bool:
    """Only an explicit opt-in in the current runtime can enable listening."""
    try:
        # Keep the supervisor responsive when a different process holds the settings lock.
        config = read_config_snapshot(paths.config_file, lock_timeout=0.25)
    except (OSError, ValueError, RecursionError):
        return False
    runtime = config.get("runtime") if config is not None else None
    return isinstance(runtime, dict) and runtime.get("background_voice_enabled") is True


def background_listening_allowed(paths: BackgroundPaths) -> bool:
    """The saved opt-in and the separate immediate privacy pause both apply."""
    try:
        return background_voice_enabled(paths) and not paths.pause_file.exists()
    except OSError:
        return False
