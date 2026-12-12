from pathlib import Path

import pytest

from baccy.config import load
from baccy.models import Settings


def test_sample_config_uses_current_users_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    sample = load(Path(__file__).parents[1] / 'doc/sample-config.toml')
    assert sample == Settings()
    assert sample.backup_root == tmp_path / 'baccy'
