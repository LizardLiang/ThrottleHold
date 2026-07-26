"""Scancode keyboard fallback backend: holds a hardware-scancode 'W'
key-down via ``SendInput``.

Explicitly experimental (tactical plan section 4.3 / decision tree):
DirectX titles commonly ignore virtual-key ``SendInput`` (what
``pynput`` emits), and even hardware-scancode ``SendInput`` may simply
be ignored by FH6. This backend exists as a labelled fallback, not the
product -- the virtual gamepad backend is. Unlike the gamepad backend,
this one *requires* the game window to hold foreground focus, since it
is a window-message-adjacent input path.

Throttle here is not analog: any ``value > 0`` means the key is held
down, ``0`` means released (``supports_analog = False``). The GUI greys
the throttle slider and pins it to "on" when this backend is selected.
"""

from __future__ import annotations

import ctypes
import sys

from throttlehold.backends.base import Availability, ControllerState, clamp01
from throttlehold.config import Config

# ctypes SendInput constants (winuser.h).
INPUT_KEYBOARD = 1
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_KEYUP = 0x0002


# --- Win32 INPUT struct, defined at module scope (winuser.h) -----------
#
# CRITICAL: the union below must define ALL THREE of the real INPUT
# union's members (mi/ki/hi), not just the one this file happens to use.
# Windows requires SendInput's cbSize argument to exactly equal
# sizeof(the real INPUT struct) or the call silently fails (returns 0,
# no exception) -- and the real struct's union is sized to its LARGEST
# member, MOUSEINPUT (32 bytes on x64), not KEYBDINPUT (24 bytes) alone.
# A union defining only `ki` computes a 32-byte INPUT instead of the
# real 40-byte one, so every SendInput call fails silently: `_held`
# flips, the engine reports HOLDING, and zero input reaches the game.
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint),
        ("dwFlags", ctypes.c_uint),
        ("time", ctypes.c_uint),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint),
        ("time", ctypes.c_uint),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint), ("union", _InputUnion)]


def _send_input_fn():
    """Lazily-configured SendInput handle with explicit argtypes/restype
    -- required for correct pointer marshaling on 64-bit Windows and to
    make a non-1 return value (failure) unambiguous."""

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = ctypes.c_uint
    return user32.SendInput


class ScancodeBackend:
    """Holds a hardware-scancode key-down for the configured key (default W)."""

    name = "scancode"
    requires_focus = True
    supports_analog = False
    supports_automation = False

    def __init__(self, cfg: Config):
        self._scancode = cfg.get("backend", "scancode_w")
        self._held = False

    def probe(self) -> Availability:
        if sys.platform != "win32":
            return Availability(False, "scancode backend requires Windows (SendInput is a Win32 API).")
        # ctypes is stdlib and imported unconditionally at module scope
        # above; if it were somehow unavailable, importing this module at
        # all would already have failed, so there is nothing left to
        # probe here beyond the platform check.
        return Availability(
            True,
            "ready (experimental -- FH6 may ignore this input path; the virtual gamepad backend is "
            "the primary mechanism)",
        )

    def open(self) -> None:
        self._held = False

    def set_throttle(self, value: float) -> None:
        want_held = clamp01(value) > 0.0
        if want_held and not self._held:
            self._send_key(key_up=False)
            self._held = True
        elif not want_held and self._held:
            self._send_key(key_up=True)
            self._held = False

    def apply_state(self, state: ControllerState) -> None:
        if state.buttons:
            raise RuntimeError(
                "The keyboard scan-code backend does not support controller buttons."
            )
        self.set_throttle(state.throttle)

    def release(self) -> None:
        if self._held:
            self._send_key(key_up=True)
            self._held = False

    def close(self) -> None:
        self.release()

    def _send_key(self, key_up: bool) -> None:
        flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if key_up else 0)

        inp = INPUT(
            type=INPUT_KEYBOARD,
            union=_InputUnion(ki=KEYBDINPUT(wVk=0, wScan=self._scancode, dwFlags=flags, time=0, dwExtraInfo=None)),
        )
        sent = _send_input_fn()(1, ctypes.byref(inp), ctypes.sizeof(inp))
        if sent != 1:
            # SendInput returns the number of events it successfully
            # inserted; 0 means the call failed outright (bad cbSize,
            # UIPI block, etc). Raise so the engine's existing
            # set_throttle-failure path (RELEASING + "backend error",
            # surfaced in the GUI) takes over instead of silently
            # pretending the key-down succeeded.
            err = ctypes.get_last_error()
            raise OSError(f"SendInput failed (sent={sent}, GetLastError={err})")
