"""Backend protocol: the seam between HoldEngine and physical/virtual input.

Every backend (virtual gamepad, scancode keyboard, or the fake test
double) implements :class:`ThrottleBackend`. ``probe()`` must never
raise -- a missing driver/dependency is a normal, expected condition
reported through :class:`Availability`, not an exception (tactical plan
section 6: "vgamepad import fails or ViGEmBus handle unavailable ->
probe() returns (False, reason). Do not auto-select the fallback.").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class Availability:
    """Result of :meth:`ThrottleBackend.probe`. Never constructed from a raised exception."""

    ok: bool
    reason: str


class GamepadButton(str, Enum):
    A = "a"
    B = "b"
    X = "x"
    Y = "y"
    DPAD_UP = "dpad_up"
    DPAD_DOWN = "dpad_down"
    DPAD_LEFT = "dpad_left"
    DPAD_RIGHT = "dpad_right"
    LEFT_SHOULDER = "left_shoulder"
    RIGHT_SHOULDER = "right_shoulder"
    MENU = "menu"
    VIEW = "view"


@dataclass(frozen=True)
class ControllerState:
    """Complete virtual-controller output for one engine tick.

    ``brake`` and ``steer`` exist because the CR farming manoeuvre needs
    them: the car has to be held against a concrete barrier with the wheels
    spinning, which is a steering input, not a button. Both default to
    neutral so every existing throttle-only caller is unaffected.
    """

    throttle: float = 0.0
    buttons: frozenset[GamepadButton] = field(default_factory=frozenset)
    brake: float = 0.0
    # Left stick X. -1.0 is full left, +1.0 full right.
    steer: float = 0.0


@runtime_checkable
class ThrottleBackend(Protocol):
    """Abstraction over a mechanism that holds a throttle value in the game.

    ``value`` passed to :meth:`set_throttle` is always a float clamped to
    ``0.0..1.0`` by the caller (HoldEngine); implementations may assume
    it is already in range but must not raise if handed an edge value.

    ``probe()`` is an instance method rather than the plan's illustrative
    ``@staticmethod`` -- the GUI constructs one instance per backend for
    the combo box anyway (it needs ``.name``/``.requires_focus`` to
    populate the list), so probing that same instance costs nothing extra
    and lets the fake test double parameterize its probe result per test.
    """

    name: str
    requires_focus: bool
    supports_analog: bool
    supports_automation: bool

    def probe(self) -> Availability: ...

    def open(self) -> None: ...

    def set_throttle(self, value: float) -> None: ...

    def apply_state(self, state: ControllerState) -> None: ...

    def release(self) -> None:
        """Return the throttle to zero. Must be idempotent -- calling this
        on an already-released or never-opened backend is a no-op, never
        an exception (spec: "Repeated release ... SHALL NOT raise")."""
        ...

    def close(self) -> None:
        """Tear down the backend. Idempotent; implies :meth:`release`."""
        ...


def clamp01(value: float) -> float:
    """Clamp a throttle value to the valid ``0.0..1.0`` range."""

    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value
