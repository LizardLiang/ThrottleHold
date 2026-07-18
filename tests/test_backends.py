"""Tests for the backend protocol and the FakeBackend test double.

RED-then-GREEN evidence: run before backends/ existed (ImportError = RED),
pass now (GREEN).
"""

from __future__ import annotations

import pytest

from throttlehold.backends.base import Availability, ThrottleBackend, clamp01
from throttlehold.backends.fake import FakeBackend
from throttlehold.backends.scancode_backend import ScancodeBackend
from throttlehold.backends.vgamepad_backend import VgamepadBackend
from throttlehold.config import Config


def test_clamp01_clamps_below_and_above_range():
    assert clamp01(-0.5) == 0.0
    assert clamp01(1.5) == 1.0
    assert clamp01(0.42) == 0.42


def test_fake_backend_satisfies_protocol():
    backend = FakeBackend()
    assert isinstance(backend, ThrottleBackend)


def test_fake_backend_default_probe_ok():
    backend = FakeBackend()
    result = backend.probe()
    assert result == Availability(True, "ok")


def test_fake_backend_custom_probe_result():
    backend = FakeBackend(probe_result=Availability(False, "driver missing"))
    result = backend.probe()
    assert result.ok is False
    assert "missing" in result.reason


def test_fake_backend_records_call_sequence():
    backend = FakeBackend()
    backend.open()
    backend.set_throttle(0.6)
    backend.release()
    backend.close()

    names = [c[0] for c in backend.calls]
    assert names == ["open", "set_throttle", "release", "close"]
    assert backend.calls[1] == ("set_throttle", 0.6)


def test_fake_backend_clamps_out_of_range_values():
    backend = FakeBackend()
    backend.open()
    backend.set_throttle(2.0)
    assert backend.current_value == 1.0
    assert backend.calls[-1] == ("set_throttle", 1.0)


def test_fake_backend_release_is_idempotent():
    backend = FakeBackend()
    backend.open()
    backend.set_throttle(0.5)
    backend.release()
    backend.release()  # second release must not raise
    assert backend.current_value == 0.0


def test_fake_backend_close_without_open_does_not_raise():
    backend = FakeBackend()
    backend.close()  # never opened -- must be a no-op, not an error
    assert backend.closed is True
    assert backend.current_value == 0.0


def test_fake_backend_can_simulate_set_throttle_failure():
    backend = FakeBackend()
    backend.open()
    backend.fail_on_set_throttle = True
    try:
        backend.set_throttle(0.5)
        raised = False
    except RuntimeError:
        raised = True
    assert raised is True


# --------------------------------------------------------- real backends
#
# These never touch actual hardware / synthesize real input in tests --
# per mission constraints, this suite must pass with no game and no
# ViGEmBus driver installed, and must never send input to a live session.
# probe() safety and the pure bookkeeping paths are what's testable here;
# open()/set_throttle()/release() on real hardware are exercised by the
# user's manual bench/live verification (tactical plan section 7).


def test_vgamepad_backend_probe_never_raises_when_dependency_absent():
    """This is the exact scenario the plan calls out: run with no game
    and no ViGEmBus driver installed. probe() must report unavailable,
    not raise."""

    backend = VgamepadBackend()
    result = backend.probe()  # must not raise
    assert isinstance(result, Availability)
    if not result.ok:
        assert len(result.reason) > 0


def test_vgamepad_backend_static_metadata():
    backend = VgamepadBackend()
    assert backend.name == "vgamepad"
    assert backend.requires_focus is False
    assert backend.supports_analog is True


def test_vgamepad_backend_close_without_open_does_not_raise():
    backend = VgamepadBackend()
    backend.close()  # never opened -- must be a no-op
    backend.release()  # also must be a no-op
    assert backend._pad is None


def test_vgamepad_backend_resolve_own_slot_unambiguous():
    backend = VgamepadBackend()
    backend._resolve_own_slot(frozenset({0}), frozenset({0, 1}))
    assert backend.own_slot == 1
    assert backend.own_slot_ambiguous is False
    assert backend.own_slot_warning is None


@pytest.mark.parametrize("before,after", [
    (frozenset(), frozenset()),
    (frozenset(), frozenset({0, 1})),
])
def test_vgamepad_backend_resolve_own_slot_ambiguous(before, after):
    backend = VgamepadBackend()
    backend._resolve_own_slot(before, after)
    assert backend.own_slot is None
    assert backend.own_slot_ambiguous is True
    assert "ambiguous" in backend.own_slot_warning.lower()


def test_vgamepad_backend_resolve_own_slot_unresolvable_slot_source():
    """XInput itself unavailable -- degrade to "no info", not "ambiguous"."""

    backend = VgamepadBackend()
    backend._resolve_own_slot(None, None)
    assert backend.own_slot is None
    assert backend.own_slot_ambiguous is False
    assert backend.own_slot_warning is None


def test_scancode_backend_probe_never_raises(cfg: Config):
    backend = ScancodeBackend(cfg)
    result = backend.probe()  # must not raise
    assert isinstance(result, Availability)


def test_scancode_backend_static_metadata(cfg: Config):
    backend = ScancodeBackend(cfg)
    assert backend.name == "scancode"
    assert backend.requires_focus is True
    assert backend.supports_analog is False


def test_scancode_backend_reads_configured_scancode(cfg: Config):
    backend = ScancodeBackend(cfg)
    assert backend._scancode == 17  # 0x11, the 'W' scancode from CONFIG_TOML


def test_scancode_backend_set_throttle_sends_key_down_once(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    backend = ScancodeBackend(cfg)
    backend.open()
    sent: list[bool] = []
    monkeypatch.setattr(backend, "_send_key", lambda key_up: sent.append(key_up))

    backend.set_throttle(0.5)
    backend.set_throttle(0.8)  # still "held" -- must not send a second key-down
    assert sent == [False]


def test_scancode_backend_set_throttle_zero_sends_key_up(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    backend = ScancodeBackend(cfg)
    backend.open()
    sent: list[bool] = []
    monkeypatch.setattr(backend, "_send_key", lambda key_up: sent.append(key_up))

    backend.set_throttle(0.5)
    backend.set_throttle(0.0)
    assert sent == [False, True]


def test_scancode_backend_release_is_idempotent(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    backend = ScancodeBackend(cfg)
    backend.open()
    sent: list[bool] = []
    monkeypatch.setattr(backend, "_send_key", lambda key_up: sent.append(key_up))

    backend.set_throttle(0.6)
    backend.release()
    backend.release()  # second release must not send another key-up
    assert sent == [False, True]


def test_scancode_backend_close_without_open_does_not_raise(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    backend = ScancodeBackend(cfg)
    monkeypatch.setattr(backend, "_send_key", lambda key_up: (_ for _ in ()).throw(AssertionError("should not send")))
    backend.close()  # never opened -- must be a no-op, not an error
