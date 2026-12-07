import logging
from pathlib import Path

from trading_platform_api.core.paths import data_dir_from


def _checkout(root):
    (root / "packages" / "api").mkdir(parents=True)
    (root / "docker-compose.yml").write_text("services: {}\n")
    module = root / "packages" / "trading-platform" / "pkg" / "core" / "paths.py"
    module.parent.mkdir(parents=True)
    return module


def test_checkout_state_lives_in_root_data(tmp_path, caplog):
    module = _checkout(tmp_path)
    with caplog.at_level(logging.WARNING):
        assert data_dir_from(module) == tmp_path / "data"
    assert not caplog.records


def test_old_apps_data_is_not_read_but_warned_about(tmp_path, caplog):
    module = _checkout(tmp_path)
    (tmp_path / "apps" / "data").mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        assert data_dir_from(module) == tmp_path / "data"
    assert "no longer read" in caplog.text


def test_outside_a_checkout_uses_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # The pytest temp folder can sit inside this checkout, so start elsewhere.
    outside = tmp_path.anchor + "no-such-site-packages/pkg/core/paths.py"
    assert data_dir_from(Path(outside)) == tmp_path / "data"
