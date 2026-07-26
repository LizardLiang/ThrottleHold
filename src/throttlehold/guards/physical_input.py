"""Physical-input takeover guard -- the subtle one (tactical plan 4.5).

Three things must all be true before this guard can fire:

1. The grace period (``guards.physical_grace_s``) since the hold started
   has elapsed -- otherwise the click/keypress that *started* the hold
   would immediately look like a takeover and stop it.
2. The game window holds foreground focus -- otherwise interacting with
   ThrottleHold's own GUI (which is a "physical" mouse click) would be
   misread as the user taking back control.
3. Real keyboard/mouse activity is observed, or a physical XInput
   gamepad slot's packet number changes -- our own virtual pad's slot is
   always excluded (see :meth:`PhysicalInputGuard.set_own_slot_diff`).

Self-detection avoidance: the composition point (wherever the virtual
pad is plugged in) must snapshot the connected XInput slots immediately
before and after plugging, then call :meth:`set_own_slot_diff` with both
snapshots. If the diff is not exactly one new slot, the gamepad half of
this guard disables itself and records a warning rather than risk firing
on our own synthesized input -- degrade, never fire spuriously.
"""

from __future__ import annotations

import time
from typing import Callable, Protocol

from throttlehold.config import Config


class ActivitySource(Protocol):
    """Tracks real keyboard/mouse activity.

    ``start``/``stop`` are optional (checked with ``getattr`` before being
    called by :class:`PhysicalInputGuard`, the same pattern used for
    ``GuardLike.on_backend_opened`` in engine.py) -- a source with no
    listeners to install/tear down (e.g. a test fake that's pre-seeded)
    simply doesn't define them."""

    def start(self) -> None:
        """Begin observing activity (e.g. install listeners)."""
        ...

    def stop(self) -> None:
        """Stop observing activity (e.g. tear down listeners)."""
        ...

    def last_activity_time(self) -> float | None:
        """Monotonic timestamp of the most recent physical keyboard/mouse
        event, or None if none has been observed yet."""
        ...


class XInputSlotSource(Protocol):
    """Tracks physical XInput gamepad slots (0-3)."""

    def connected_slots(self) -> frozenset[int]: ...

    def packet_number(self, slot: int) -> int | None:
        """XInput's ``dwPacketNumber`` for this slot, or None if the slot
        is not connected. The packet number increments on every state
        change, so watching it change is cheaper and more reliable than
        diffing full controller state."""
        ...


class ForegroundSource(Protocol):
    def is_game_foreground(self) -> bool: ...


class PynputActivitySource:
    """Production activity source: pynput keyboard + mouse listeners."""

    def __init__(self):
        self._last_time: float | None = None
        self._kb_listener = None
        self._mouse_listener = None

    def _mark(self, *_args, **_kwargs) -> None:
        self._last_time = time.monotonic()

    def start(self) -> None:
        from pynput import keyboard, mouse

        self._kb_listener = keyboard.Listener(on_press=self._mark)
        self._mouse_listener = mouse.Listener(on_move=self._mark, on_click=self._mark, on_scroll=self._mark)
        self._kb_listener.start()
        self._mouse_listener.start()

    def stop(self) -> None:
        if self._kb_listener is not None:
            self._kb_listener.stop()
            self._kb_listener = None
        if self._mouse_listener is not None:
            self._mouse_listener.stop()
            self._mouse_listener = None

    def last_activity_time(self) -> float | None:
        return self._last_time


class XInputCtypesSource:
    """Production XInput slot source via ctypes XInputGetState."""

    ERROR_SUCCESS = 0

    def __init__(self):
        import ctypes

        self._xinput = ctypes.windll.xinput1_4  # type: ignore[attr-defined]

        class _XInputState(ctypes.Structure):
            _fields_ = [
                ("dwPacketNumber", ctypes.c_uint),
                ("Gamepad", ctypes.c_byte * 12),
            ]

        self._State = _XInputState

    def connected_slots(self) -> frozenset[int]:
        import ctypes

        connected = set()
        for slot in range(4):
            state = self._State()
            result = self._xinput.XInputGetState(slot, ctypes.byref(state))
            if result == self.ERROR_SUCCESS:
                connected.add(slot)
        return frozenset(connected)

    def packet_number(self, slot: int) -> int | None:
        import ctypes

        state = self._State()
        result = self._xinput.XInputGetState(slot, ctypes.byref(state))
        if result != self.ERROR_SUCCESS:
            return None
        return int(state.dwPacketNumber)


class Win32ForegroundSource:
    """Production foreground source: is the foreground window the game?"""

    def __init__(self, window_title_substring: str):
        self._substring = window_title_substring.lower()

    def is_game_foreground(self) -> bool:
        import os

        import win32gui
        import win32process

        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return False
        # Skip GetWindowText for our own process's windows before calling
        # it, same reasoning as Win32WindowFinder._callback in
        # window_watch.py: for a same-process window, GetWindowText sends
        # WM_GETTEXT and blocks until the owning (GUI) thread pumps
        # messages, which can hang if that thread is itself blocked (e.g.
        # on HoldEngine's lock). The game window can never be our own
        # process, so skipping it here is behaviour-preserving.
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid == os.getpid():
            return False
        title = win32gui.GetWindowText(hwnd)
        return self._substring in title.lower()


class PhysicalInputGuard:
    """Guard: fires "physical input" when the user takes manual control."""

    name = "physical_input"

    def __init__(
        self,
        cfg: Config,
        activity_source: ActivitySource,
        xinput_source: XInputSlotSource,
        foreground_source: ForegroundSource,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._grace_s = cfg.get("guards", "physical_grace_s")
        self._activity_source = activity_source
        self._xinput_source = xinput_source
        self._foreground_source = foreground_source
        self._clock = clock

        self._start_time: float | None = None
        self._own_slot: int | None = None
        self._gamepad_half_enabled = True
        self._warning: str | None = None
        self._baseline_activity_time: float | None = None
        self._known_packet_numbers: dict[int, int | None] = {}
        self._suppressed_until = 0.0

    def suppress_for(self, seconds: float) -> None:
        """Ignore our own short keyboard injection window.

        Automation uses this only while entering a numeric EventLab share
        code. Baselines are still refreshed so injected events cannot fire
        immediately after suppression ends.
        """

        self._suppressed_until = max(self._suppressed_until, self._clock() + max(0.0, seconds))

    def set_own_slot_diff(self, before: frozenset[int], after: frozenset[int]) -> None:
        """Resolve which XInput slot is our own virtual pad from a
        before/after snapshot taken across the plug-in event. If the
        diff is ambiguous (0 or >1 new slots), disable the gamepad half
        of this guard and record a visible warning instead of guessing.
        """

        new_slots = after - before
        if len(new_slots) == 1:
            self._own_slot = next(iter(new_slots))
            self._gamepad_half_enabled = True
            self._warning = None
        else:
            self._own_slot = None
            self._gamepad_half_enabled = False
            self._warning = (
                f"physical_input guard: ambiguous XInput slot diff ({len(new_slots)} new slot(s) "
                f"detected, expected exactly 1) -- disabling physical-gamepad takeover detection; "
                "keyboard/mouse detection stays active."
            )

    @property
    def warning(self) -> str | None:
        """Non-None when the gamepad half of this guard is disabled due
        to an ambiguous slot diff. The GUI shows this prominently."""
        return self._warning

    def on_backend_opened(self, backend: object) -> None:
        """Optional hook HoldEngine calls right after ``backend.open()``
        succeeds (see engine.GuardLike). Reads the backend's own
        before/after XInput slot diff -- computed by the backend itself,
        since it is the one causing the plug event -- and applies it the
        same way :meth:`set_own_slot_diff` would. Backends that never
        plug a virtual pad (e.g. the scancode backend) simply don't
        define these attributes, so ``getattr`` defaults leave this
        guard's gamepad-half detection untouched."""

        own_slot = getattr(backend, "own_slot", None)
        ambiguous = getattr(backend, "own_slot_ambiguous", False)
        warning = getattr(backend, "own_slot_warning", None)

        if ambiguous:
            self._own_slot = None
            self._gamepad_half_enabled = False
            self._warning = warning
        elif own_slot is not None:
            self._own_slot = own_slot
            self._gamepad_half_enabled = True
            self._warning = None
        # else: backend has no slot info (e.g. scancode backend) -- leave
        # this guard's existing gamepad-half configuration untouched.

    def start(self) -> None:
        start_source = getattr(self._activity_source, "start", None)
        if start_source is not None:
            start_source()
        self._start_time = self._clock()
        self._baseline_activity_time = self._activity_source.last_activity_time()
        self._known_packet_numbers = {
            slot: self._xinput_source.packet_number(slot) for slot in self._xinput_source.connected_slots()
        }

    def poll(self) -> str | None:
        if self._start_time is None:
            return None
        if self._clock() - self._start_time < self._grace_s:
            return None
        if not self._foreground_source.is_game_foreground():
            return None

        last_activity = self._activity_source.last_activity_time()
        if self._clock() < self._suppressed_until:
            self._baseline_activity_time = last_activity
            self._known_packet_numbers = {
                slot: self._xinput_source.packet_number(slot)
                for slot in self._xinput_source.connected_slots()
            }
            return None
        if last_activity is not None and (
            self._baseline_activity_time is None or last_activity > self._baseline_activity_time
        ):
            self._baseline_activity_time = last_activity
            return "physical input"

        if self._gamepad_half_enabled:
            for slot in self._xinput_source.connected_slots():
                if slot == self._own_slot:
                    continue
                pkt = self._xinput_source.packet_number(slot)
                prev = self._known_packet_numbers.get(slot)
                self._known_packet_numbers[slot] = pkt
                if prev is not None and pkt is not None and pkt != prev:
                    return "physical input"

        return None

    def stop(self) -> None:
        stop_source = getattr(self._activity_source, "stop", None)
        if stop_source is not None:
            stop_source()
        self._start_time = None
        self._suppressed_until = 0.0
