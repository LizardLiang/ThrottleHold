"""Test double for ThrottleBackend. Records the full call sequence so
engine/guard tests can assert exactly what the engine did to the
backend without touching any real hardware or driver.
"""

from __future__ import annotations

from throttlehold.backends.base import Availability, ControllerState, clamp01


class FakeBackend:
    """In-memory ThrottleBackend that records every call.

    ``fail_on_set_throttle`` lets a test simulate a backend raising mid-hold
    (spec: "Backend error mid-hold" -> engine must release, end the hold,
    and surface the error).
    """

    def __init__(
        self,
        name: str = "fake",
        requires_focus: bool = False,
        supports_analog: bool = True,
        probe_result: Availability | None = None,
    ):
        self.name = name
        self.requires_focus = requires_focus
        self.supports_analog = supports_analog
        self.supports_automation = True
        self._probe_result = probe_result if probe_result is not None else Availability(True, "ok")

        self.calls: list[tuple[str, object | None]] = []
        self.is_open = False
        self.current_value = 0.0
        self.current_state = ControllerState()
        self.closed = False

        self.fail_on_set_throttle = False
        self.fail_on_release = False

    def probe(self) -> Availability:
        self.calls.append(("probe", None))
        return self._probe_result

    def open(self) -> None:
        self.calls.append(("open", None))
        self.is_open = True
        self.closed = False

    def set_throttle(self, value: float) -> None:
        clamped = clamp01(value)
        self.calls.append(("set_throttle", clamped))
        if self.fail_on_set_throttle:
            raise RuntimeError("fake backend: simulated set_throttle failure")
        self.current_value = clamped
        self.current_state = ControllerState(throttle=clamped)

    def apply_state(self, state: ControllerState) -> None:
        normalized = ControllerState(clamp01(state.throttle), frozenset(state.buttons))
        self.calls.append(("apply_state", normalized))  # type: ignore[arg-type]
        if self.fail_on_set_throttle:
            raise RuntimeError("fake backend: simulated apply_state failure")
        self.current_state = normalized
        self.current_value = normalized.throttle

    def release(self) -> None:
        self.calls.append(("release", None))
        if self.fail_on_release:
            raise RuntimeError("fake backend: simulated release failure")
        self.current_value = 0.0
        self.current_state = ControllerState()

    def close(self) -> None:
        self.calls.append(("close", None))
        # close() implies release(): always zero the value, even if the
        # backend was never opened, matching the idempotence contract.
        self.current_value = 0.0
        self.current_state = ControllerState()
        self.closed = True
        self.is_open = False
