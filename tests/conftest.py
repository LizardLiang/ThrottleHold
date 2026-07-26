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

[gui]
owner_thread_join_timeout_s = 2.0

[automation]
poll_interval_s = 0.05
ocr_poll_interval_s = 0.5
ocr_min_confidence = 0.45
stage_timeout_s = 20.0
button_pulse_s = 0.12
menu_settle_s = 0.45
loading_fallback_s = 3.0
typing_key_delay_s = 0.0
share_code_clear_presses = 12
event_start_timeout_s = 45.0
free_roam_return_timeout_s = 90.0
approach_timeout_s = 4.0
motion_still_ratio = 1.5
motion_still_floor = 0.35
motion_move_ratio = 4.0
motion_move_floor = 1.5
motion_contact_samples = 5

[motion]
downscale = 8
ground_top = 0.55
ground_bottom = 0.97
ground_left_from = 0.03
ground_left_to = 0.40
ground_right_from = 0.63
ground_right_to = 0.97
plume_top = 0.72
plume_bottom = 0.99
plume_from = 0.36
plume_to = 0.66

[session]
throttle_pct = 50
backend = "vgamepad"
guard_panic_enabled = true
guard_window_enabled = true
guard_physical_enabled = true
always_on_top = true
mode = "manual"
language = "en"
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
