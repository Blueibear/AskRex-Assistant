from pathlib import Path

import pytest


@pytest.fixture
def background_voice_opt_in(tmp_path: Path) -> Path:
    config = tmp_path / "config" / "rex_config.json"
    config.parent.mkdir()
    config.write_text('{"runtime":{"background_voice_enabled":true}}', encoding="utf-8")
    return config
