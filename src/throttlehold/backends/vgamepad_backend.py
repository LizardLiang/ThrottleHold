"""Virtual Xbox 360 gamepad backend via ViGEmBus + vgamepad.

Primary backend (tactical plan section 1): a ViGEmBus virtual pad is
indistinguishable from real hardware at the XInput API layer, gives an
analog trigger, and -- decisively for a GUI app -- does not require the
game to hold foreground focus, because it is a device rather than a
window-message source.

``vgamepad`` and the ViGEmBus driver handle are both optional at import
time: :meth:`VgamepadBackend.probe` never raises. A missing package or
missing/not-running driver is reported through :class:`Availability`
exactly like any other expected-absent dependency (tactical plan
decision tree: "Do not auto-select the fallback.").
"""

from __future__ import annotations

import atexit

from throttlehold.backends.base import Availability, ControllerState, GamepadButton, clamp01
from throttlehold.guards.physical_input import XInputCtypesSource


class VgamepadBackend:
    """Holds the right trigger of a virtual Xbox 360 controller."""

    name = "vgamepad"
    requires_focus = False
    supports_analog = True
    supports_automation = True

    def __init__(self):
        self._pad = None
        self._atexit_registered = False

        # Populated by open(); read by the physical-input guard via
        # HoldEngine's on_backend_opened hook (see guards/physical_input.py).
        self.own_slot: int | None = None
        self.own_slot_ambiguous: bool = False
        self.own_slot_warning: str | None = None

    def probe(self) -> Availability:
        try:
            import vgamepad
        except ImportError as exc:
            return Availability(
                False,
                f"vgamepad package not installed ({exc}). Run 'pip install vgamepad' and see README "
                "for the one-time ViGEmBus driver install.",
            )
        try:
            pad = vgamepad.VX360Gamepad()
        except Exception as exc:
            # Typical cause: ViGEmBus driver not installed / not running.
            return Availability(
                False,
                f"ViGEmBus driver not installed or not running ({exc}). See README for the one-time "
                "admin install of ViGEmBus.",
            )
        try:
            pad.reset()
            pad.update()
        except Exception as exc:
            # Contract (backends/base.py): probe() must never raise -- a
            # transient ViGEmBus hiccup here is just as "expected absent"
            # as a failed VX360Gamepad() construction above.
            return Availability(False, f"ViGEmBus driver reported an error during probe ({exc}).")
        finally:
            del pad
        return Availability(True, "ready")

    def open(self) -> None:
        if self._pad is not None:
            return
        import vgamepad

        before = self._safe_connected_slots()
        self._pad = vgamepad.VX360Gamepad()
        after = self._safe_connected_slots()
        self._resolve_own_slot(before, after)

        if not self._atexit_registered:
            # Belt-and-braces: if the process exits without a clean
            # release() (e.g. an unhandled exception outside HoldEngine's
            # own try/finally), the pad still gets unplugged.
            atexit.register(self.close)
            self._atexit_registered = True

    def set_throttle(self, value: float) -> None:
        self.apply_state(ControllerState(throttle=value))

    def apply_state(self, state: ControllerState) -> None:
        if self._pad is None:
            return
        import vgamepad as vg

        scaled = int(round(clamp01(state.throttle) * 255))
        self._pad.right_trigger(value=scaled)
        self._pad.left_trigger(value=int(round(clamp01(state.brake) * 255)))
        # Written every tick, like the trigger and every button below: the
        # state object is the complete output, so a state with no steering
        # must actively re-centre the stick rather than inherit the previous
        # tick's deflection.
        self._pad.left_joystick_float(
            x_value_float=max(-1.0, min(1.0, state.steer)), y_value_float=0.0
        )
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_B)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_START)
        self._pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK)
        mapping = {
            GamepadButton.A: vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
            GamepadButton.B: vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
            GamepadButton.X: vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
            GamepadButton.Y: vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
            GamepadButton.DPAD_UP: vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
            GamepadButton.DPAD_DOWN: vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
            GamepadButton.DPAD_LEFT: vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
            GamepadButton.DPAD_RIGHT: vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            GamepadButton.LEFT_SHOULDER: vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
            GamepadButton.RIGHT_SHOULDER: vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
            GamepadButton.MENU: vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
            GamepadButton.VIEW: vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
        }
        for button in state.buttons:
            self._pad.press_button(button=mapping[button])
        self._pad.update()

    def release(self) -> None:
        if self._pad is None:
            return
        self._pad.reset()
        self._pad.update()

    def close(self) -> None:
        if self._pad is None:
            return
        try:
            self.release()
        finally:
            self._pad = None

    @staticmethod
    def _safe_connected_slots() -> frozenset[int] | None:
        """Best-effort XInput slot snapshot. Returns None (rather than
        raising) if XInput itself is unavailable -- the own-slot
        resolution below degrades to "unresolved" in that case, which
        the physical-input guard treats as "no slot info", not
        "ambiguous"; the gamepad-half of that guard is a separate degree
        of protection layered on top of correct real-device detection and
        is not required for the trigger hold itself to work."""

        try:
            return XInputCtypesSource().connected_slots()
        except Exception:
            return None

    def _resolve_own_slot(self, before: frozenset[int] | None, after: frozenset[int] | None) -> None:
        if before is None or after is None:
            self.own_slot = None
            self.own_slot_ambiguous = False
            self.own_slot_warning = None
            return

        new_slots = after - before
        if len(new_slots) == 1:
            self.own_slot = next(iter(new_slots))
            self.own_slot_ambiguous = False
            self.own_slot_warning = None
        else:
            self.own_slot = None
            self.own_slot_ambiguous = True
            self.own_slot_warning = (
                f"vgamepad backend: ambiguous XInput slot diff ({len(new_slots)} new slot(s) "
                "detected while plugging the virtual pad, expected exactly 1) -- the physical-input "
                "guard's gamepad-half detection has been disabled to avoid a false takeover trigger."
            )
