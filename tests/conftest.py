"""Shared fixtures for the ThrottleHold test suite.

Consolidates the config-fixture TOML text and the ``FakeClock`` test
double that were previously copy-pasted, near-identically, across
test_engine.py, test_guards.py, test_config.py, and test_backends.py
(Hermes code review finding, Tier 4 Minimal/reuse-check: four
independent copies had already started to drift -- test_engine.py's
FakeClock carried a docstring test_guards.py's copy lacked).

Fixtures/symbols defined here are available to every test module in this
directory without import (pytest's usual conftest.py auto-discovery);
``CONFIG_TOML`` and ``FakeClock`` themselves are plain module symbols and
still need an explicit ``from conftest import ...`` where a test module
uses them directly (e.g. for type hints or to build a custom ``Config``
outside the shared ``cfg`` fixture).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from throttlehold.config import Config

CONFIG_TOML = """
[engine]
tick_interval_s = 0.05
release_lock_timeout_s = 2.0

[backend]
default = "vgamepad"
scancode_w = 17

[guards]
panic_hotkey = "<ctrl>+<alt>+<space>"
window_poll_interval_s = 0.5
window_title_substring = "Forza Horizon"
physical_grace_s = 2.0

[session]
throttle_pct = 50
backend = "vgamepad"
guard_panic_enabled = true
guard_window_enabled = true
guard_physical_enabled = true
always_on_top = true
"""


class FakeClock:
    """Manually-advanced clock so grace-period timing is deterministic."""

    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    shipped = tmp_path / "config.toml"
    shipped.write_text(CONFIG_TOML, encoding="utf-8")
    return Config.load(shipped, user_path=tmp_path / "user" / "config.toml")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
