"""HoldEngine -- the throttle-hold state machine and single backend owner.

State machine: ``IDLE -> ARMED (grace) -> HOLDING -> RELEASING -> IDLE``,
plus a terminal ``ERROR`` state reached only when the backend cannot even
be opened.

Design invariants (tactical plan section 4.4 and section 8 "Stuck
throttle" risk):

* **Single owner thread touches the backend.** The GUI and guards never
  call backend methods directly; they submit commands (`start`, `stop`,
  `set_level`) through :attr:`HoldEngine.commands`, a `queue.Queue`
  drained once per :meth:`tick`. Every backend-touching step inside
  :meth:`tick` (starting, reasserting throttle, releasing) runs under
  ``self._lock`` -- the same lock :meth:`release_now` acquires -- so
  those steps can never run concurrently with :meth:`release_now`, even
  though :meth:`release_now` can be invoked from a different thread
  (``atexit``, Qt's ``aboutToQuit``). The one part of ``tick`` that
  deliberately runs *outside* the lock is guard polling
  (:meth:`_poll_guards`): guards may perform blocking Win32 I/O (e.g.
  ``EnumWindows``/``GetWindowText`` in the window-watch guard), and
  holding ``_lock`` across that call would let a guard's I/O stall the
  GUI thread's :meth:`status`, which takes the same lock on every
  20Hz refresh tick -- a same-process ``GetWindowText`` needs the GUI
  thread to pump messages to return, so blocking the GUI thread on
  ``_lock`` while a guard sends it a ``WM_GETTEXT`` deadlocks both
  threads permanently. Because polling runs unlocked, it can briefly
  race a concurrent :meth:`release_now` from another thread; ``tick``
  re-checks state after re-acquiring the lock before acting on a
  guard's stop reason, so a reason from a hold that was already
  released concurrently is discarded rather than resurrected.
* **Guaranteed release on every exit path.** The production run loop
  (:meth:`run`) wraps its tick loop in ``try/finally`` calling
  :meth:`release_now`; :meth:`release_now` is also registered with
  ``atexit`` at construction time, and the GUI additionally wires it to
  Qt's ``aboutToQuit`` and its own ``closeEvent``. :meth:`release_now`
  is idempotent and never raises.
"""

from __future__ import annotations

import atexit
import logging
import queue
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable, Protocol

from throttlehold.backends.base import ThrottleBackend, clamp01
from throttlehold.config import Config

_LOGGER = logging.getLogger(__name__)


class State(str, Enum):
    IDLE = "idle"
    ARMED = "armed"
    HOLDING = "holding"
    RELEASING = "releasing"
    ERROR = "error"


class GuardLike(Protocol):
    """Structural shape guards must satisfy. Defined locally (rather than
    imported from guards/base.py) so engine.py has no dependency on the
    guards package, matching the plan's build order (engine before
    guards). guards/base.py's ``Guard`` protocol is written to this same
    shape.

    ``on_backend_opened`` is optional (checked with ``getattr`` before
    calling) -- only the physical-input guard uses it, to learn which
    XInput slot the just-opened backend claimed as its own so it can be
    excluded from takeover detection (tactical plan 4.5)."""

    name: str

    def start(self) -> None: ...

    def poll(self) -> str | None: ...

    def stop(self) -> None: ...


@dataclass(frozen=True)
class _Command:
    kind: str  # "start" | "stop" | "set_level"
    payload: float | str | None = None


@dataclass(frozen=True)
class EngineStatus:
    """Immutable snapshot handed to the GUI each tick."""

    state: State
    elapsed_s: float
    backend_name: str
    effective_throttle: float
    stop_reason: str | None
    last_error: str | None


_ACTIVE_STATES = (State.ARMED, State.HOLDING)


class HoldEngine:
    """Owns exactly one :class:`ThrottleBackend` and drives it through the
    hold state machine. Construct one per app run."""

    def __init__(
        self,
        backend: ThrottleBackend,
        guards: Iterable[GuardLike],
        cfg: Config,
        clock: Callable[[], float] = time.monotonic,
        register_atexit: bool = True,
    ):
        self._backend = backend
        self._guards = list(guards)
        self._cfg = cfg
        self._clock = clock
        self._tick_interval_s = cfg.get("engine", "tick_interval_s")
        self._grace_s = cfg.get("guards", "physical_grace_s")
        self._release_lock_timeout_s = cfg.get("engine", "release_lock_timeout_s")

        self.commands: "queue.Queue[_Command]" = queue.Queue()

        self._state = State.IDLE
        self._throttle_target = 0.0
        self._start_time: float | None = None
        self._stop_reason: str | None = None
        self._last_error: str | None = None

        self._lock = threading.RLock()

        if register_atexit:
            atexit.register(self.release_now)

    # -- command submission: safe from any thread (GUI, guard callbacks) --

    def submit_start(self, throttle: float) -> None:
        self.commands.put(_Command("start", clamp01(throttle)))

    def submit_stop(self, reason: str = "user") -> None:
        self.commands.put(_Command("stop", reason))

    def submit_set_level(self, throttle: float) -> None:
        self.commands.put(_Command("set_level", clamp01(throttle)))

    # -- read-only status, safe from any thread --

    @property
    def state(self) -> State:
        with self._lock:
            return self._state

    def status(self) -> EngineStatus:
        with self._lock:
            elapsed = 0.0
            if self._start_time is not None and self._state in (*_ACTIVE_STATES, State.RELEASING):
                elapsed = self._clock() - self._start_time
            effective = self._throttle_target if self._state in _ACTIVE_STATES else 0.0
            return EngineStatus(
                state=self._state,
                elapsed_s=elapsed,
                backend_name=getattr(self._backend, "name", "unknown"),
                effective_throttle=effective,
                stop_reason=self._stop_reason,
                last_error=self._last_error,
            )

    # -- single-tick step: the owner-thread heartbeat. Tests call this
    # directly against a FakeBackend/injected clock instead of running a
    # real thread. --

    def tick(self) -> EngineStatus:
        with self._lock:
            self._drain_commands()
            if self._state == State.ARMED:
                self._advance_armed_to_holding()
            # Guards are polled in both ARMED and HOLDING: the panic
            # hotkey and game-window watchdog must be able to abort a
            # hold during the grace countdown too, not just after it
            # ("stuck throttle" is the #1 risk this app is designed
            # around -- tactical plan section 8). The one guard that
            # must NOT fire on the very input that started the hold is
            # PhysicalInputGuard, and it suppresses itself: its own
            # ``poll()`` (physical_input.py) checks elapsed time against
            # ``guards.physical_grace_s`` before considering any
            # activity, using the *same* config key that defines this
            # engine's ARMED duration (``self._grace_s`` above) -- so it
            # structurally cannot fire before this engine would have
            # already advanced past ARMED anyway.
            poll_needed = self._state in _ACTIVE_STATES

        # Deliberately outside `self._lock`: guard.poll() may perform
        # blocking Win32 I/O (window-watch's EnumWindows/GetWindowText),
        # and the GUI thread's status() blocks on this same lock at 20Hz
        # -- holding the lock across a guard poll can deadlock the GUI
        # thread against itself when a guard enumerates our own window.
        # Only the owner thread calls tick(), so this is still a single
        # unlocked step, not concurrent guard polling.
        stop_reason = self._poll_guards() if poll_needed else None

        with self._lock:
            # Apply the poll result under the lock, re-checking state
            # first: a concurrent release_now() (atexit / Qt
            # aboutToQuit) could have already ended the hold while the
            # poll above ran unlocked, in which case this stop reason is
            # stale and must be discarded rather than resurrected.
            if stop_reason is not None and self._state in _ACTIVE_STATES:
                self._begin_releasing(stop_reason)
            if self._state in _ACTIVE_STATES:
                self._reassert_throttle()
            # Not `elif`: `_reassert_throttle()` above can itself push the
            # state to RELEASING (backend error mid-hold) within this same
            # tick, and that must be finished immediately, not next tick.
            if self._state == State.RELEASING:
                self._finish_releasing()
        return self.status()

    def _drain_commands(self) -> None:
        while True:
            try:
                cmd = self.commands.get_nowait()
            except queue.Empty:
                break
            self._handle_command(cmd)

    def _handle_command(self, cmd: _Command) -> None:
        if cmd.kind == "start":
            if self._state in (State.IDLE, State.ERROR):
                self._do_start(float(cmd.payload))
        elif cmd.kind == "stop":
            if self._state in _ACTIVE_STATES:
                self._begin_releasing(str(cmd.payload) if cmd.payload else "user")
        elif cmd.kind == "set_level":
            if self._state in _ACTIVE_STATES:
                self._throttle_target = float(cmd.payload)

    def _do_start(self, throttle: float) -> None:
        self._last_error = None
        self._stop_reason = None
        try:
            self._backend.open()
            self._throttle_target = throttle
            self._backend.set_throttle(throttle)
        except Exception as exc:
            self._last_error = str(exc)
            self._safe_release_backend()
            self._state = State.ERROR
            self._stop_reason = "backend error"
            return
        self._start_time = self._clock()
        self._state = State.ARMED
        for guard in self._guards:
            hook = getattr(guard, "on_backend_opened", None)
            if hook is not None:
                try:
                    hook(self._backend)
                except Exception as exc:
                    self._last_error = f"guard on_backend_opened error ({getattr(guard, 'name', 'unknown')}): {exc}"
            try:
                guard.start()
            except Exception as exc:  # a misbehaving guard must not block the hold
                self._last_error = f"guard start error ({getattr(guard, 'name', 'unknown')}): {exc}"

    def _advance_armed_to_holding(self) -> None:
        if self._state == State.ARMED and self._start_time is not None:
            if self._clock() - self._start_time >= self._grace_s:
                self._state = State.HOLDING

    def _poll_guards(self) -> str | None:
        """Poll each guard for a stop reason and return the first one
        found (or None). Called from :meth:`tick` *without* ``self._lock``
        held -- see the module docstring and the call site in
        :meth:`tick` for why. Deliberately does not touch engine state
        itself; the caller applies the result under the lock."""
        for guard in self._guards:
            try:
                reason = guard.poll()
            except Exception as exc:
                reason = f"guard error ({getattr(guard, 'name', 'unknown')}): {exc}"
            if reason:
                return reason
        return None

    def _reassert_throttle(self) -> None:
        try:
            self._backend.set_throttle(self._throttle_target)
        except Exception as exc:
            self._last_error = str(exc)
            self._begin_releasing("backend error")

    def _begin_releasing(self, reason: str) -> None:
        self._stop_reason = reason
        self._state = State.RELEASING

    def _finish_releasing(self) -> None:
        self._safe_release_backend()
        for guard in self._guards:
            try:
                guard.stop()
            except Exception as exc:
                self._last_error = f"guard stop error ({getattr(guard, 'name', 'unknown')}): {exc}"
        self._start_time = None
        self._state = State.IDLE

    def _safe_release_backend(self) -> None:
        try:
            self._backend.release()
        except Exception as exc:
            self._last_error = str(exc)
        try:
            self._backend.close()
        except Exception as exc:
            self._last_error = str(exc)

    def release_now(self) -> None:
        """Guaranteed release entry point. Idempotent and never raises;
        safe to call from any thread and from any state, including after
        the owner thread has already stopped ticking. Wired to
        ``atexit`` at construction time; the GUI additionally wires this
        to Qt's ``aboutToQuit`` and its own ``closeEvent``.

        This is the final backstop against a stuck throttle (tactical
        plan section 8), so it must not itself be able to hang forever.
        The lock acquire is therefore bounded by
        ``engine.release_lock_timeout_s``: if the owner thread has
        wedged mid-tick while holding ``self._lock``, an unbounded
        acquire here would turn this backstop into a guaranteed hang.
        If the acquire times out, the backend is still forced to
        release/close *without* the lock -- both calls are documented
        and unit-tested idempotent (see ``backends/fake.py`` /
        ``test_backends.py``), so a rare race against a wedged tick is
        strictly safer than never releasing at all."""

        acquired = self._lock.acquire(timeout=self._release_lock_timeout_s)
        if not acquired:
            _LOGGER.error(
                "release_now(): lock acquire timed out after %.1fs -- owner "
                "thread appears wedged; forcing backend release without "
                "the lock",
                self._release_lock_timeout_s,
            )
            self._safe_release_backend()
            return
        try:
            self._safe_release_backend()
            if self._state in (*_ACTIVE_STATES, State.RELEASING):
                self._stop_reason = self._stop_reason or "shutdown"
            self._state = State.IDLE
            self._start_time = None
        finally:
            self._lock.release()

    # -- production owner-thread loop --

    def run(self, stop_event: threading.Event, sleep: Callable[[float], None] = time.sleep) -> None:
        """Run the tick loop until ``stop_event`` is set. Always releases
        the backend on the way out, even if a tick raises unexpectedly."""

        try:
            while not stop_event.is_set():
                self.tick()
                sleep(self._tick_interval_s)
        finally:
            self.release_now()
