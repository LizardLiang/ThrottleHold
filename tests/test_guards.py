"""Tests for guards/: panic hotkey, window watchdog, and the physical-input
takeover guard. All hardware/OS-level sources are injected fakes -- no
pynput listener, win32gui call, or XInputGetState call is ever made here.

RED-then-GREEN evidence: run before guards/ existed (ImportError = RED),
pass now (GREEN, see final pytest run). Required coverage per the
tactical plan build order: grace period, own-XInput-slot exclusion, and
ambiguous-slot-diff degradation.
"""

from __future__ import annotations

import pytest

from conftest import FakeClock
from throttlehold.config import Config
from throttlehold.guards.panic_hotkey import PanicHotkeyGuard
from throttlehold.guards.physical_input import PhysicalInputGuard
from throttlehold.guards.window_watch import WindowWatchGuard


# ---------------------------------------------------------------- panic hotkey


class FakeHotkeySource:
    def __init__(self, hotkey_spec: str):
        self.hotkey_spec = hotkey_spec
        self.started = False
        self.stopped = False
        self._pressed = False

    def start(self) -> None:
        self.started = True

    def press(self) -> None:
        """Test helper: simulate the hotkey firing."""
        self._pressed = True

    def pressed(self) -> bool:
        if self._pressed:
            self._pressed = False
            return True
        return False

    def stop(self) -> None:
        self.stopped = True


def test_panic_hotkey_guard_uses_configured_spec(cfg: Config):
    sources: list[FakeHotkeySource] = []

    def factory(spec: str) -> FakeHotkeySource:
        src = FakeHotkeySource(spec)
        sources.append(src)
        return src

    guard = PanicHotkeyGuard(cfg, source_factory=factory)
    guard.start()
    assert sources[0].hotkey_spec == "<ctrl>+<alt>+<space>"
    assert sources[0].started is True


def test_panic_hotkey_guard_no_reason_when_not_pressed(cfg: Config):
    guard = PanicHotkeyGuard(cfg, source_factory=FakeHotkeySource)
    guard.start()
    assert guard.poll() is None


def test_panic_hotkey_guard_fires_once_when_pressed(cfg: Config):
    holder: dict[str, FakeHotkeySource] = {}

    def factory(spec: str) -> FakeHotkeySource:
        holder["source"] = FakeHotkeySource(spec)
        return holder["source"]

    guard = PanicHotkeyGuard(cfg, source_factory=factory)
    guard.start()
    holder["source"].press()

    assert guard.poll() == "panic hotkey"
    assert guard.poll() is None  # edge-triggered: does not fire twice


def test_panic_hotkey_guard_stop_stops_source(cfg: Config):
    holder: dict[str, FakeHotkeySource] = {}

    def factory(spec: str) -> FakeHotkeySource:
        holder["source"] = FakeHotkeySource(spec)
        return holder["source"]

    guard = PanicHotkeyGuard(cfg, source_factory=factory)
    guard.start()
    guard.stop()
    assert holder["source"].stopped is True


# ---------------------------------------------------------------- window watch


class FakeWindowFinder:
    def __init__(self, present: bool = True):
        self.present = present
        self.calls = 0

    def any_window_matches(self, substring: str) -> bool:
        self.calls += 1
        self.last_substring = substring
        return self.present


def test_window_watch_no_reason_while_window_present(cfg: Config, clock: FakeClock):
    finder = FakeWindowFinder(present=True)
    guard = WindowWatchGuard(cfg, finder=finder, clock=clock)
    guard.start()
    assert guard.poll() is None
    assert finder.last_substring == "Forza Horizon"


def test_window_watch_fires_when_window_absent(cfg: Config, clock: FakeClock):
    finder = FakeWindowFinder(present=False)
    guard = WindowWatchGuard(cfg, finder=finder, clock=clock)
    guard.start()
    assert guard.poll() == "game window lost"


def test_window_watch_throttles_polling_to_configured_interval(cfg: Config, clock: FakeClock):
    finder = FakeWindowFinder(present=True)
    guard = WindowWatchGuard(cfg, finder=finder, clock=clock)
    guard.start()

    guard.poll()
    calls_after_first = finder.calls
    assert calls_after_first == 1

    clock.advance(0.1)  # well under the configured 0.5s interval
    guard.poll()
    assert finder.calls == calls_after_first  # not re-checked yet

    clock.advance(0.5)  # now past the interval
    guard.poll()
    assert finder.calls == calls_after_first + 1


# ------------------------------------------------------------ physical input


class FakeActivitySource:
    def __init__(self):
        self._last_time: float | None = None

    def bump(self, t: float) -> None:
        self._last_time = t

    def last_activity_time(self) -> float | None:
        return self._last_time


class FakeXInputSource:
    def __init__(self, slots: frozenset[int] | None = None):
        self._packet_numbers: dict[int, int] = {}
        if slots:
            for slot in slots:
                self._packet_numbers[slot] = 0

    def plug_slot(self, slot: int) -> None:
        self._packet_numbers[slot] = 0

    def bump_packet(self, slot: int) -> None:
        self._packet_numbers[slot] = self._packet_numbers.get(slot, 0) + 1

    def connected_slots(self) -> frozenset[int]:
        return frozenset(self._packet_numbers.keys())

    def packet_number(self, slot: int) -> int | None:
        return self._packet_numbers.get(slot)


class FakeForegroundSource:
    def __init__(self, game_foreground: bool = True):
        self.game_foreground = game_foreground

    def is_game_foreground(self) -> bool:
        return self.game_foreground


def make_physical_guard(cfg, clock, slots=None, foreground=True):
    activity = FakeActivitySource()
    xinput = FakeXInputSource(slots)
    fg = FakeForegroundSource(foreground)
    guard = PhysicalInputGuard(cfg, activity, xinput, fg, clock=clock)
    return guard, activity, xinput, fg


def test_physical_guard_grace_period_suppresses_immediate_activity(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock)
    guard.start()
    activity.bump(clock.now)  # activity right at start (e.g. the click that started the hold)

    assert guard.poll() is None  # still within the 2.0s grace period

    clock.advance(1.9)
    assert guard.poll() is None  # still under grace


def test_physical_guard_fires_after_grace_period_elapses(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock)
    guard.start()

    clock.advance(2.5)  # past the 2.0s grace period
    activity.bump(clock.now)

    assert guard.poll() == "physical input"


def test_physical_guard_ignores_activity_only_seen_at_start(cfg: Config, clock: FakeClock):
    """Activity that happened at/before start (the baseline) must not
    count as a takeover once grace elapses -- only *new* activity after
    the baseline should fire."""

    guard, activity, xinput, fg = make_physical_guard(cfg, clock)
    activity.bump(clock.now)  # baseline activity before start() is even called
    guard.start()

    clock.advance(2.5)
    assert guard.poll() is None  # no new activity since baseline


def test_physical_guard_requires_game_foreground(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock, foreground=False)
    guard.start()
    clock.advance(2.5)
    activity.bump(clock.now)

    assert guard.poll() is None  # GUI has focus, not the game -- must not fire

    fg.game_foreground = True
    assert guard.poll() == "physical input"


def test_physical_guard_excludes_own_xinput_slot(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock, slots=frozenset({1}))
    guard.set_own_slot_diff(before=frozenset(), after=frozenset({1}))
    guard.start()
    clock.advance(2.5)

    xinput.bump_packet(1)  # our own virtual pad's packet number changing
    assert guard.poll() is None  # must be excluded, not mistaken for a takeover
    assert guard.warning is None


def test_physical_guard_fires_on_other_slot_activity(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock, slots=frozenset({1}))
    guard.set_own_slot_diff(before=frozenset(), after=frozenset({1}))
    xinput.plug_slot(0)  # a real DualSense/controller in a different slot
    guard.start()
    clock.advance(2.5)

    xinput.bump_packet(0)
    assert guard.poll() == "physical input"


@pytest.mark.parametrize("before,after", [
    (frozenset(), frozenset()),                 # 0 new slots
    (frozenset(), frozenset({0, 1})),            # 2 new slots
    (frozenset({0}), frozenset({0, 1, 2})),      # 2 new slots, nonzero baseline
])
def test_physical_guard_ambiguous_slot_diff_disables_gamepad_half(cfg: Config, clock: FakeClock, before, after):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock, slots=after)
    guard.set_own_slot_diff(before=before, after=after)

    assert guard.warning is not None
    assert "ambiguous" in guard.warning.lower()

    guard.start()
    clock.advance(2.5)

    # Gamepad half disabled: bumping any connected slot's packet number
    # must NOT fire, since we can no longer tell which slot is ours.
    for slot in after:
        xinput.bump_packet(slot)
    assert guard.poll() is None

    # Keyboard/mouse half stays active even though the gamepad half degraded.
    activity.bump(clock.now)
    assert guard.poll() == "physical input"


def test_physical_guard_unambiguous_diff_clears_prior_warning(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock, slots=frozenset({2}))
    guard.set_own_slot_diff(before=frozenset(), after=frozenset({0, 1}))  # ambiguous first
    assert guard.warning is not None

    guard.set_own_slot_diff(before=frozenset(), after=frozenset({2}))  # then resolved
    assert guard.warning is None


class FakeOpenedBackend:
    """Stand-in for a backend after open() -- exposes whatever slot info
    it resolved, exactly as VgamepadBackend does."""

    def __init__(self, own_slot=None, own_slot_ambiguous=False, own_slot_warning=None):
        self.own_slot = own_slot
        self.own_slot_ambiguous = own_slot_ambiguous
        self.own_slot_warning = own_slot_warning


def test_physical_guard_on_backend_opened_resolves_slot(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock, slots=frozenset({1}))
    guard.on_backend_opened(FakeOpenedBackend(own_slot=1))
    guard.start()
    clock.advance(2.5)

    xinput.bump_packet(1)
    assert guard.poll() is None  # excluded via the backend-resolved slot
    assert guard.warning is None


def test_physical_guard_on_backend_opened_ambiguous_disables_gamepad_half(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock, slots=frozenset({0, 1}))
    guard.on_backend_opened(
        FakeOpenedBackend(own_slot=None, own_slot_ambiguous=True, own_slot_warning="ambiguous slot diff")
    )
    assert guard.warning == "ambiguous slot diff"

    guard.start()
    clock.advance(2.5)
    xinput.bump_packet(0)
    xinput.bump_packet(1)
    assert guard.poll() is None  # gamepad half disabled

    activity.bump(clock.now)
    assert guard.poll() == "physical input"  # keyboard/mouse half still active


def test_physical_guard_on_backend_opened_no_slot_info_leaves_guard_unchanged(cfg: Config, clock: FakeClock):
    """Backends with no virtual pad (e.g. scancode) expose no slot
    attributes -- the guard's gamepad-half detection must stay active
    exactly as constructed, since there's no self-detection risk."""

    guard, activity, xinput, fg = make_physical_guard(cfg, clock, slots=frozenset({0}))
    guard.on_backend_opened(FakeOpenedBackend())  # no attributes set beyond defaults
    guard.start()
    clock.advance(2.5)

    xinput.bump_packet(0)
    assert guard.poll() == "physical input"  # still detects real controller activity


def test_physical_guard_stop_resets_start_time(cfg: Config, clock: FakeClock):
    guard, activity, xinput, fg = make_physical_guard(cfg, clock)
    guard.start()
    clock.advance(2.5)
    guard.stop()
    activity.bump(clock.now)
    assert guard.poll() is None  # stopped -- start_time is None, poll is inert
