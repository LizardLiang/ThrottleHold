"""Tests for config.py: load/merge/persist round-trip.

RED-then-GREEN evidence (see implementation-notes.md): these tests were
run before config.py existed (import error = RED) and pass now (GREEN).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from conftest import CONFIG_TOML as SHIPPED_CONFIG
from throttlehold.config import Config, _deep_merge, default_config_path, user_config_path


def test_default_config_path_in_source_checkout(monkeypatch):
    """Un-frozen: config.toml sits at the repo root, two parents up."""

    monkeypatch.delattr(sys, "frozen", raising=False)
    assert default_config_path().name == "config.toml"
    assert default_config_path().exists(), "shipped config.toml missing from the checkout"


def test_default_config_path_when_frozen_onefile(monkeypatch, tmp_path: Path):
    """Frozen onefile: config.toml is unpacked under sys._MEIPASS.

    Regression guard for the PyInstaller build -- the source-checkout
    ``parents[2]`` walk is meaningless inside a bundle, and getting it
    wrong makes the built exe refuse to start while dev runs fine.
    """

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert default_config_path() == tmp_path / "config.toml"


def test_default_config_path_when_frozen_onedir(monkeypatch, tmp_path: Path):
    """Frozen onedir: no _MEIPASS, so datas sit beside the executable."""

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "ThrottleHold.exe"))
    assert default_config_path() == tmp_path / "config.toml"


@pytest.fixture
def shipped_config_path(tmp_path: Path) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(SHIPPED_CONFIG, encoding="utf-8")
    return p


@pytest.fixture
def user_config_dir(tmp_path: Path) -> Path:
    return tmp_path / "user" / "config.toml"


def test_load_missing_default_raises(tmp_path: Path):
    missing = tmp_path / "does_not_exist.toml"
    with pytest.raises(FileNotFoundError):
        Config.load(missing, user_path=tmp_path / "user.toml")


def test_load_defaults_only(shipped_config_path: Path, user_config_dir: Path):
    cfg = Config.load(shipped_config_path, user_path=user_config_dir)
    assert cfg.get("engine", "tick_interval_s") == 0.05
    assert cfg.get("session", "throttle_pct") == 50
    assert cfg.get("backend", "default") == "vgamepad"


def test_get_missing_section_raises(shipped_config_path: Path, user_config_dir: Path):
    cfg = Config.load(shipped_config_path, user_path=user_config_dir)
    with pytest.raises(KeyError):
        cfg.section("nope")


def test_get_missing_key_raises(shipped_config_path: Path, user_config_dir: Path):
    cfg = Config.load(shipped_config_path, user_path=user_config_dir)
    with pytest.raises(KeyError):
        cfg.get("engine", "nope")


def test_save_then_reload_round_trips_session(shipped_config_path: Path, user_config_dir: Path):
    cfg = Config.load(shipped_config_path, user_path=user_config_dir)
    cfg.set("session", "throttle_pct", 77)
    cfg.set("session", "backend", "scancode")
    cfg.set("session", "guard_physical_enabled", False)
    cfg.save()

    assert user_config_dir.is_file()

    reloaded = Config.load(shipped_config_path, user_path=user_config_dir)
    assert reloaded.get("session", "throttle_pct") == 77
    assert reloaded.get("session", "backend") == "scancode"
    assert reloaded.get("session", "guard_physical_enabled") is False
    # Sections not touched by save() still come from shipped defaults.
    assert reloaded.get("engine", "tick_interval_s") == 0.05


def test_user_override_does_not_shadow_new_shipped_keys(shipped_config_path: Path, user_config_dir: Path):
    # Simulate a stale user file that predates a newly shipped key.
    user_config_dir.parent.mkdir(parents=True, exist_ok=True)
    user_config_dir.write_text('[session]\nthrottle_pct = 90\n', encoding="utf-8")

    cfg = Config.load(shipped_config_path, user_path=user_config_dir)
    assert cfg.get("session", "throttle_pct") == 90
    # Other session keys still come from the shipped default, not lost.
    assert cfg.get("session", "backend") == "vgamepad"


def test_deep_merge_recurses_nested_sections():
    base = {"a": {"x": 1, "y": 2}, "b": {"z": 3}}
    overrides = {"a": {"x": 10}}
    merged = _deep_merge(base, overrides)
    assert merged == {"a": {"x": 10, "y": 2}, "b": {"z": 3}}
    # base is untouched
    assert base == {"a": {"x": 1, "y": 2}, "b": {"z": 3}}


def test_user_config_path_uses_appdata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    p = user_config_path()
    assert p == tmp_path / "ThrottleHold" / "config.toml"
