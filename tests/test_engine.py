"""Tests for HoldEngine -- the load-bearing test file (tactical plan
section 5, step 3). Drives the state machine tick-by-tick against
FakeBackend, an injected fake clock, and fake guards; no real hardware,
thread, or Qt event loop involved.

RED-then-GREEN evidence: run before engine.py existed (ImportError = RED,
verified during implementation), pass now (GREEN, see final pytest run).
"""

from __future__ import annotations

import threading
import time

import pytest

from conftest import FakeClock
from test_guards import FakeActivitySource, FakeForegroundSource, FakeXInputSource
from throttlehold.backends.base import Availability
from throttlehold.backends.fake import FakeBackend
from throttlehold.config import Config
from throttlehold.engine import EngineStatus, HoldEngine, State
from throttlehold.guards.physical_input import PhysicalInputGuard


class FakeGuard:
    """Records start()/poll()/stop() calls; poll() returns a scripted
    reason (or None) each time it's called, driven by a test."""

    def __init__(self, name: str = "fake-guard"):
        self.name = name
        self.started = 0
        self.stopped = 0
        self.poll_calls = 0
        self.next_reason: str | None = None
        self.raise_on_poll: Exception | None = None

    def start(self) -> None:
        self.started += 1

    def poll(self) -> str | None:
        self.poll_calls += 1
        if self.raise_on_poll is not None:
            raise self.raise_on_poll
        return self.next_reason

    def stop(self) -> None:
        self.stopped += 1


def make_engine(cfg: Config, clock: FakeClock, backend: FakeBackend | None = None, guards=None):
    backend = backend if backend is not None else FakeBackend()
    guards = guards if guards is not None else []
    return HoldEngine(backend, guards, cfg, clock=clock, register_atexit=False), backend


def test_initial_state_is_idle(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    status = engine.status()
    assert status.state == State.IDLE
    assert status.effective_throttle == 0.0
    assert backend.calls == []


def test_start_opens_backend_and_enters_armed(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.6)
    status = engine.tick()

    assert status.state == State.ARMED
    assert status.effective_throttle == 0.6
    assert ("open", None) in backend.calls
    assert ("set_throttle", 0.6) in backend.calls


def test_armed_transitions_to_holding_after_grace_period(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.6)
    engine.tick()
    assert engine.state == State.ARMED

    clock.advance(1.0)  # under the 2.0s grace period configured above
    engine.tick()
    assert engine.state == State.ARMED

    clock.advance(1.5)  # now past grace
    status = engine.tick()
    assert status.state == State.HOLDING


def test_holding_reasserts_throttle_every_tick(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # now HOLDING

    set_calls_before = len([c for c in backend.calls if c[0] == "set_throttle"])
    engine.tick()
    set_calls_after = len([c for c in backend.calls if c[0] == "set_throttle"])
    assert set_calls_after > set_calls_before


def test_set_level_updates_effective_throttle_while_holding(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING

    engine.submit_set_level(0.9)
    status = engine.tick()
    assert status.effective_throttle == 0.9
    assert ("set_throttle", 0.9) in backend.calls


def test_stop_command_releases_and_returns_to_idle(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING

    engine.submit_stop("user")
    releasing_status = engine.tick()
    assert releasing_status.state == State.IDLE  # release completes within the same tick
    assert releasing_status.stop_reason == "user"
    assert ("release", None) in backend.calls
    assert ("close", None) in backend.calls
    assert backend.current_value == 0.0


def test_guard_poll_reason_stops_hold_with_that_reason(cfg: Config, clock: FakeClock):
    panic = FakeGuard("panic_hotkey")
    engine, backend = make_engine(cfg, clock, guards=[panic])
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING

    panic.next_reason = "panic hotkey"
    status = engine.tick()
    assert status.stop_reason == "panic hotkey"
    assert status.state == State.IDLE
    assert backend.current_value == 0.0


@pytest.mark.parametrize("reason", ["panic hotkey", "game window lost", "physical input"])
def test_every_documented_stop_reason_releases_the_backend(cfg: Config, clock: FakeClock, reason: str):
    guard = FakeGuard("guard")
    engine, backend = make_engine(cfg, clock, guards=[guard])
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()

    guard.next_reason = reason
    status = engine.tick()
    assert status.stop_reason == reason
    assert backend.current_value == 0.0


class FakeSlotAwareGuard(FakeGuard):
    """A guard exposing the optional on_backend_opened hook, like
    PhysicalInputGuard, so engine wiring of that hook is covered here."""

    def __init__(self, name: str = "slot-aware-guard"):
        super().__init__(name)
        self.opened_with_backend = None

    def on_backend_opened(self, backend) -> None:
        self.opened_with_backend = backend


def test_on_backend_opened_hook_called_for_guards_that_define_it(cfg: Config, clock: FakeClock):
    guard = FakeSlotAwareGuard()
    plain_guard = FakeGuard("plain-guard")  # no hook -- must be skipped without error
    engine, backend = make_engine(cfg, clock, guards=[guard, plain_guard])

    engine.submit_start(0.5)
    engine.tick()

    assert guard.opened_with_backend is backend
    assert guard.started == 1
    assert plain_guard.started == 1


def test_guards_started_on_hold_start_and_stopped_on_release(cfg: Config, clock: FakeClock):
    guard = FakeGuard()
    engine, backend = make_engine(cfg, clock, guards=[guard])
    engine.submit_start(0.5)
    engine.tick()
    assert guard.started == 1
    assert guard.stopped == 0

    engine.submit_stop("user")
    engine.tick()
    assert guard.stopped == 1


def test_guards_polled_during_armed_but_physical_guard_still_respects_its_own_grace(
    cfg: Config, clock: FakeClock
):
    """WARNING W2 fix -- REWRITES test_guard_grace_period_not_polled_while_armed.

    The old test asserted ``guard.poll_calls == 0`` while ARMED: guards
    were blanket-suppressed for the whole grace countdown, which meant
    the panic hotkey and game-window watchdog were needlessly inert
    during ARMED too -- a real safety gap ("stuck throttle" is the #1
    risk this app is designed around, tactical plan section 8). That
    assertion encoded the old, now-deliberately-changed behavior and is
    replaced by this test, which asserts the new contract:

    1. A generic guard (standing in for panic_hotkey / window_watch) CAN
       stop a hold while still ARMED -- it is polled and honored.
    2. A real PhysicalInputGuard, also polled starting in ARMED now, still
       cannot fire on the input that started the hold -- not because the
       engine withholds polling it, but because of its OWN internal grace
       check in physical_input.py (poll(): ``self._clock() -
       self._start_time < self._grace_s``), unit-tested directly in
       test_guards.py. That check uses ``guards.physical_grace_s`` -- the
       same config key that defines this engine's ARMED duration
       (``HoldEngine._grace_s``) -- so it structurally cannot fire before
       the engine would have advanced past ARMED anyway.
    """

    # -- 1. a non-physical guard fires immediately and IS honored while ARMED.
    panic = FakeGuard("panic_hotkey")
    panic.next_reason = "panic hotkey"
    engine, backend = make_engine(cfg, clock, guards=[panic])
    engine.submit_start(0.5)
    status = engine.tick()

    assert panic.poll_calls == 1  # polled during ARMED, unlike the old contract
    assert status.stop_reason == "panic hotkey"
    assert status.state == State.IDLE  # RELEASING resolves within the same tick
    assert backend.current_value == 0.0

    # -- 2. a real PhysicalInputGuard is polled from ARMED onward too, but its
    # own grace check still suppresses it against the input that started the hold.
    activity, xinput, fg = FakeActivitySource(), FakeXInputSource(), FakeForegroundSource(True)
    physical = PhysicalInputGuard(cfg, activity, xinput, fg, clock=clock)
    engine2, backend2 = make_engine(cfg, clock, guards=[physical])
    engine2.submit_start(0.6)
    status2 = engine2.tick()  # ARMED; physical.start() called, no activity observed yet
    assert status2.state == State.ARMED

    activity.bump(clock.now)  # new physical activity right after the hold starts
    status3 = engine2.tick()  # guard IS polled (unlike before this fix) ...
    assert status3.state == State.ARMED  # ... but its own grace check suppresses it
    assert status3.stop_reason is None
    assert backend2.current_value == 0.6  # hold uninterrupted

    # -- once its own grace period has genuinely elapsed, it still fires
    # normally -- proving the fix didn't silently disable it.
    clock.advance(3.0)  # past guards.physical_grace_s (2.0s)
    engine2.tick()  # engine's own ARMED window (same config key) has also elapsed
    activity.bump(clock.now)  # fresh activity now that grace has elapsed
    status4 = engine2.tick()
    assert status4.stop_reason == "physical input"
    assert status4.state == State.IDLE
    assert backend2.current_value == 0.0


def test_guard_raising_is_treated_as_a_stop_reason_not_propagated(cfg: Config, clock: FakeClock):
    guard = FakeGuard()
    guard.raise_on_poll = RuntimeError("guard blew up")
    engine, backend = make_engine(cfg, clock, guards=[guard])
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING

    status = engine.tick()  # should not raise
    assert status.state == State.IDLE
    assert "guard blew up" in status.stop_reason
    assert backend.current_value == 0.0


def test_backend_open_failure_enters_error_state(cfg: Config, clock: FakeClock):
    backend = FakeBackend(probe_result=Availability(True, "ok"))
    original_open = backend.open

    def failing_open():
        raise RuntimeError("driver not found")

    backend.open = failing_open  # type: ignore[method-assign]

    engine, _ = make_engine(cfg, clock, backend=backend)
    engine.submit_start(0.5)
    status = engine.tick()

    assert status.state == State.ERROR
    assert status.stop_reason == "backend error"
    assert "driver not found" in status.last_error


def test_backend_set_throttle_failure_mid_hold_releases_and_surfaces_error(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING

    backend.fail_on_set_throttle = True
    status = engine.tick()

    assert status.state == State.IDLE
    assert status.stop_reason == "backend error"
    assert status.last_error is not None
    assert backend.current_value == 0.0  # release still ran despite the failure


def test_release_now_is_idempotent_and_never_raises(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.5)
    engine.tick()

    engine.release_now()
    engine.release_now()  # second call must not raise
    engine.release_now()  # third call must not raise

    assert engine.state == State.IDLE
    assert backend.current_value == 0.0


def test_release_now_safe_before_any_start(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.release_now()  # never started; must be a no-op, not an error
    assert engine.state == State.IDLE
    assert backend.current_value == 0.0


def test_release_now_from_holding_stops_the_hold(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.8)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING
    assert backend.current_value == 0.8

    engine.release_now()
    assert engine.state == State.IDLE
    assert backend.current_value == 0.0
    assert engine.status().stop_reason == "shutdown"


def test_release_now_completes_and_still_releases_backend_when_lock_held_by_wedged_thread(
    cfg: Config, clock: FakeClock
):
    """BLOCKER B4 regression.

    release_now() is the final backstop against a stuck throttle (atexit
    / Qt aboutToQuit / closeEvent). Before the fix it acquired the engine
    lock unboundedly: if the owner thread wedged mid-tick while holding
    that lock, release_now() would block forever -- turning the one path
    that exists to prevent a stuck throttle into the thing that
    guarantees it. This is the whole point of the fix, so it is the
    whole point of this test: simulate a wedged owner thread holding the
    real lock, and prove release_now() still returns promptly AND still
    forces the backend to release/close.
    """

    cfg.set("engine", "release_lock_timeout_s", 0.2)  # short so the test stays fast
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.7)
    engine.tick()  # ARMED; backend opened, throttle set to 0.7
    assert backend.current_value == 0.7

    lock_acquired = threading.Event()
    release_wedge = threading.Event()

    def wedge() -> None:
        # Simulates a hung tick: acquires the real engine lock and holds
        # it well past release_lock_timeout_s.
        with engine._lock:
            lock_acquired.set()
            release_wedge.wait(timeout=5)

    wedge_thread = threading.Thread(target=wedge, daemon=True)
    wedge_thread.start()
    assert lock_acquired.wait(timeout=2), "background thread failed to acquire the lock"

    release_done = threading.Event()

    def call_release_now() -> None:
        engine.release_now()
        release_done.set()

    caller_thread = threading.Thread(target=call_release_now, daemon=True)
    start = time.monotonic()
    caller_thread.start()
    # Bounded wait so THIS TEST can never hang even if the fix regresses --
    # unlike a bare join(), a timed wait lets us assert failure instead of
    # deadlocking the test run.
    finished_in_time = release_done.wait(timeout=1.5)
    elapsed = time.monotonic() - start

    release_wedge.set()  # let the wedged thread (and, if regressed, the caller) finish
    wedge_thread.join(timeout=2)
    caller_thread.join(timeout=2)

    assert finished_in_time, "release_now() did not return within the bounded lock timeout"
    assert elapsed < 1.0  # bounded by release_lock_timeout_s (0.2s), not the wedge
    assert ("release", None) in backend.calls
    assert ("close", None) in backend.calls
    assert backend.current_value == 0.0


class BlockingGuard:
    """Guard whose poll() blocks on a threading.Event until the test
    releases it, simulating a guard mid-flight in blocking Win32 I/O
    (e.g. window-watch's EnumWindows/GetWindowText) at the exact moment
    tick()'s phase (b) is unlocked. Used to force the interleaving that
    the tick() phase-split (see engine.py module docstring) exists to
    make safe: a concurrent release_now() landing while poll() is still
    in flight must not let poll()'s eventually-returned reason resurrect
    the hold."""

    name = "blocking-guard"

    def __init__(self) -> None:
        self.poll_started = threading.Event()
        self.release_poll = threading.Event()
        # Only the test's designated concurrent tick should block; the
        # setup ticks that drive ARMED -> HOLDING must poll like a normal,
        # instant guard (matching FakeGuard's default `next_reason=None`
        # behavior) or they'd hang before the background thread even exists.
        self.armed_to_block = False

    def start(self) -> None:
        pass

    def poll(self) -> str | None:
        if not self.armed_to_block:
            return None
        self.poll_started.set()
        self.release_poll.wait(timeout=5)
        return "guard reason"

    def stop(self) -> None:
        pass


def test_concurrent_release_now_during_unlocked_guard_poll_is_not_resurrected(
    cfg: Config, clock: FakeClock
):
    """Regression test for the tick() phase-split fix.

    tick() drains commands and computes ``poll_needed`` under the lock,
    then calls ``_poll_guards()`` (blocking Win32 I/O in real guards)
    WITHOUT the lock held, then re-acquires the lock to apply the result
    -- re-checking state first so a reason from a hold already ended by a
    concurrent release_now() is discarded rather than resurrected
    (engine.py module docstring; tick() lines ~206-220). This is the
    single most safety-critical property in the file: this app's #1
    documented risk is a stuck throttle, and a regression here would mean
    a hold silently comes back to life, with the wheel re-armed, right
    after the code path whose entire job is to guarantee release.

    No existing test forces an interleaving across the unlock boundary --
    every other test drives tick() synchronously on one thread. This test
    runs tick() on a background thread, lets it block inside
    _poll_guards(), calls release_now() from the main thread while that
    poll is confirmed in flight, and only then lets the stale "guard
    reason" resolve.
    """

    guard = BlockingGuard()
    engine, backend = make_engine(cfg, clock, guards=[guard])
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING
    assert backend.current_value == 0.5

    guard.armed_to_block = True  # only the upcoming concurrent tick should block
    tick_done = threading.Event()

    def run_tick() -> None:
        engine.tick()
        tick_done.set()

    tick_thread = threading.Thread(target=run_tick, daemon=True)
    tick_thread.start()

    assert guard.poll_started.wait(timeout=2), (
        "tick() never reached the unlocked guard poll -- test setup is broken"
    )

    # tick() is now confirmed blocked inside the UNLOCKED _poll_guards()
    # call. release_now() must be able to run concurrently without
    # deadlocking, and must win: it releases and closes the backend and
    # sets state to IDLE before the guard's stale reason ever surfaces.
    engine.release_now()

    guard.release_poll.set()  # let phase (b) return "guard reason" -- now stale
    assert tick_done.wait(timeout=2), "tick() did not complete after guard poll unblocked"
    tick_thread.join(timeout=2)

    assert engine.state == State.IDLE
    assert backend.current_value == 0.0  # backend stayed released

    status = engine.status()
    assert status.stop_reason == "shutdown"  # release_now()'s reason, not the stale "guard reason"

    # The actual anti-resurrection assertion: no set_throttle call is
    # allowed after the release -- a final value of 0.0 alone would not
    # prove the throttle was never briefly re-armed in between.
    release_index = backend.calls.index(("release", None))
    calls_after_release = backend.calls[release_index + 1 :]
    assert not any(call[0] == "set_throttle" for call in calls_after_release), (
        f"backend was re-armed after release_now() released it: {calls_after_release}"
    )


def test_start_command_ignored_while_already_holding(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(3.0)
    engine.tick()  # HOLDING

    open_calls_before = len([c for c in backend.calls if c[0] == "open"])
    engine.submit_start(0.9)  # should be ignored -- already active
    status = engine.tick()
    open_calls_after = len([c for c in backend.calls if c[0] == "open"])

    assert open_calls_after == open_calls_before
    assert status.effective_throttle == 0.5  # unchanged by the ignored start


def test_run_loop_releases_backend_on_stop_event(cfg: Config, clock: FakeClock):
    import threading

    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.7)

    stop_event = threading.Event()
    ticks = {"n": 0}

    def fake_sleep(_dt: float) -> None:
        ticks["n"] += 1
        clock.advance(cfg.get("engine", "tick_interval_s"))
        if ticks["n"] > 5:
            stop_event.set()

    engine.run(stop_event, sleep=fake_sleep)

    assert backend.current_value == 0.0
    assert ("close", None) in backend.calls


def test_status_elapsed_s_tracks_time_since_start(cfg: Config, clock: FakeClock):
    engine, backend = make_engine(cfg, clock)
    engine.submit_start(0.5)
    engine.tick()
    clock.advance(1.25)
    status = engine.status()
    assert status.elapsed_s == pytest.approx(1.25)
