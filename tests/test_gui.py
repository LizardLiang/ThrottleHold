"""Tests for gui/main_window.py's start/stop-acknowledgement race.

HADES's live-instrumented repro (headed, scancode backend) proved that
immediately after START is clicked, ``_refresh_status`` can read a status
snapshot still showing ``State.IDLE`` -- the queued ``submit_start`` command
hasn't been drained by the owner thread yet (``queue.Queue``, up to
``engine.tick_interval_s`` later) -- and misreads that pre-acknowledgement
IDLE as "hold ended", reverting the button to START and logging a bogus
``hold ended (reason: unknown)`` while the hold is actually running fine.

These tests drive ``_refresh_status`` against a fake engine whose
``.state``/``.status()`` a test controls directly, so the race is
reproducible without timing-dependent thread/QTimer coordination. No real
backend, guard hook, or engine tick loop is involved (guards are disabled
and ``HoldEngine`` is monkeypatched out) -- this exercises exactly
``_start_hold`` and ``_refresh_status``, the two methods HADES identified.

RED-then-GREEN evidence: run against the pre-fix main_window.py (button-text
based "hold ended" detection) -- failed, see implementation-notes.md for the
captured RED output. Passes now (GREEN, see final pytest run) against the
fix (explicit ``_hold_requested``/``_hold_seen_active`` intent tracking).
"""

from __future__ import annotations

import threading

import pytest

import throttlehold.gui.main_window as main_window_module
from throttlehold.automation import AutomationStage, AutomationStatus
from throttlehold.config import Config
from throttlehold.engine import EngineStatus, State
from throttlehold.gui.main_window import MainWindow


class _FakeEngine:
    """Stand-in for HoldEngine: a test drives ``.state``/``.status()``
    directly instead of a real tick loop draining a command queue."""

    def __init__(self) -> None:
        self._state = State.IDLE
        self.stop_reason: str | None = None
        self.last_error: str | None = None
        self.start_calls: list[float] = []
        self.stop_calls: list[str] = []

    @property
    def state(self) -> State:
        return self._state

    def set_state(self, state: State, *, stop_reason: str | None = None, last_error: str | None = None) -> None:
        self._state = state
        self.stop_reason = stop_reason
        self.last_error = last_error

    def status(self) -> EngineStatus:
        return EngineStatus(
            state=self._state,
            elapsed_s=0.0,
            backend_name="fake",
            effective_throttle=1.0,
            stop_reason=self.stop_reason,
            last_error=self.last_error,
        )

    def submit_start(self, level: float) -> None:
        self.start_calls.append(level)

    def submit_stop(self, reason: str) -> None:
        self.stop_calls.append(reason)

    def submit_set_level(self, level: float) -> None:
        pass

    def run(self, stop_event: threading.Event) -> None:
        # Real HoldEngine.run() is the owner-thread tick loop; the fake
        # returns immediately so _start_hold's daemon thread exits right
        # away instead of looping against a real backend.
        pass

    def release_now(self) -> None:
        pass


@pytest.fixture
def window(qtbot, cfg: Config, monkeypatch):
    fake_engine = _FakeEngine()
    monkeypatch.setattr(main_window_module, "HoldEngine", lambda backend, guards, config: fake_engine)

    win = MainWindow(cfg)
    qtbot.addWidget(win)
    # Drive _refresh_status manually/deterministically -- the real 50ms
    # QTimer racing with test assertions is exactly the bug under test.
    win._status_timer.stop()

    # No guard hooks (pynput/win32gui/XInput) need to run for this test.
    win._panic_checkbox.setChecked(False)
    win._window_checkbox.setChecked(False)
    win._physical_checkbox.setChecked(False)

    # scancode always probes ok=True on win32 (vgamepad may be absent in
    # this environment -- see repro.py).
    win._backend_combo.setCurrentIndex(win._backend_combo.findData("scancode"))

    win._fake_engine = fake_engine
    return win


def test_unacknowledged_idle_after_start_does_not_revert_button(window):
    fake = window._fake_engine
    window._start_hold()
    assert window._start_stop_button.text() == "STOP"

    # Race window: engine hasn't drained the queued start command yet and
    # is still legitimately reporting IDLE.
    fake.set_state(State.IDLE)
    window._refresh_status()
    assert window._start_stop_button.text() == "STOP"
    assert "hold ended" not in window._log_view.toPlainText()

    # Engine catches up: ARMED then HOLDING -- button must stay STOP.
    fake.set_state(State.ARMED)
    window._refresh_status()
    assert window._start_stop_button.text() == "STOP"

    fake.set_state(State.HOLDING)
    window._refresh_status()
    assert window._start_stop_button.text() == "STOP"
    assert "hold ended" not in window._log_view.toPlainText()

    # Genuine end after having been observed active (e.g. RELEASING -> IDLE
    # from a user stop) must still revert correctly.
    fake.set_state(State.RELEASING)
    window._refresh_status()
    assert window._start_stop_button.text() == "STOP"

    fake.set_state(State.IDLE, stop_reason="user")
    window._refresh_status()
    assert window._start_stop_button.text() == "START"
    assert "hold ended (reason: user)" in window._log_view.toPlainText()


def test_straight_to_error_backend_failure_reverts_immediately(window):
    fake = window._fake_engine
    window._start_hold()
    assert window._start_stop_button.text() == "STOP"

    # HoldEngine._do_start's exception path can jump straight from a
    # queued IDLE to ERROR without ever passing through ARMED -- this must
    # NOT be swallowed by the "wait for acknowledgement" logic above.
    fake.set_state(State.ERROR, last_error="backend.open() failed")
    window._refresh_status()
    assert window._start_stop_button.text() == "START"
    assert "hold ended (backend error: backend.open() failed)" in window._log_view.toPlainText()


def test_repeated_start_stop_cycles_each_revert_correctly(window):
    fake = window._fake_engine
    for _cycle in range(2):
        window._start_hold()
        assert window._start_stop_button.text() == "STOP"

        fake.set_state(State.IDLE)  # unacknowledged race window
        window._refresh_status()
        assert window._start_stop_button.text() == "STOP"

        fake.set_state(State.ARMED)
        window._refresh_status()
        assert window._start_stop_button.text() == "STOP"

        window._stop_hold("user")
        fake.set_state(State.RELEASING)
        window._refresh_status()
        assert window._start_stop_button.text() == "STOP"

        fake.set_state(State.IDLE, stop_reason="user")
        window._refresh_status()
        assert window._start_stop_button.text() == "START"


class _FakeAutomationEngine:
    """Stand-in for AutomationEngine: a test drives ``.stage``/``.status()``
    directly instead of a real owner thread draining a command queue."""

    def __init__(self) -> None:
        self._stage = AutomationStage.IDLE
        self.stop_reason: str | None = None
        self.last_error: str | None = None
        self.start_calls: list = []
        self.stop_calls: list[str] = []

    @property
    def stage(self) -> AutomationStage:
        return self._stage

    def set_stage(
        self,
        stage: AutomationStage,
        *,
        stop_reason: str | None = None,
        last_error: str | None = None,
    ) -> None:
        self._stage = stage
        self.stop_reason = stop_reason
        self.last_error = last_error

    def status(self) -> AutomationStatus:
        return AutomationStatus(
            stage=self._stage,
            profile="cr",
            elapsed_s=0.0,
            cycle_count=0,
            detected_text="",
            ocr_confidence=0.0,
            stop_reason=self.stop_reason,
            last_error=self.last_error,
        )

    def submit_start(self, profile) -> None:
        self.start_calls.append(profile)

    def submit_stop(self, reason: str = "user") -> None:
        self.stop_calls.append(reason)

    def run(self, stop_event: threading.Event) -> None:
        pass

    def release_now(self) -> None:
        pass


@pytest.fixture
def automation_window(window, monkeypatch):
    fake = _FakeAutomationEngine()
    monkeypatch.setattr(
        main_window_module, "AutomationEngine", lambda *args, **kwargs: fake
    )
    key = window._current_backend_key()
    # The CR profile needs an automation-capable backend; the fixture's
    # scancode double is manual-only.
    monkeypatch.setattr(window._backends[key], "supports_automation", True, raising=False)
    window._mode_combo.setCurrentIndex(window._mode_combo.findData("cr"))
    window._fake_automation = fake
    return window


def test_unacknowledged_idle_after_automation_start_does_not_revert_button(automation_window):
    """Regression: the automation branch had no acknowledgement gating.

    submit_start() only queues, so the next _refresh_status legitimately still
    reads IDLE -- which reverted the button to START immediately after every
    automation start, exactly the bug already fixed for manual holds.
    """
    win = automation_window
    fake = win._fake_automation
    win._start_automation()
    assert win._start_stop_button.text() == "STOP"

    # Race window: owner thread has not drained the queued start yet.
    fake.set_stage(AutomationStage.IDLE)
    win._refresh_status()
    assert win._start_stop_button.text() == "STOP"
    assert "automation ended" not in win._log_view.toPlainText()

    fake.set_stage(AutomationStage.NAVIGATING)
    win._refresh_status()
    assert win._start_stop_button.text() == "STOP"

    fake.set_stage(AutomationStage.FARMING)
    win._refresh_status()
    assert win._start_stop_button.text() == "STOP"
    assert "automation ended" not in win._log_view.toPlainText()

    # Genuine end after having been observed active must still revert.
    fake.set_stage(AutomationStage.IDLE, stop_reason="user")
    win._refresh_status()
    assert win._start_stop_button.text() == "START"
    assert "automation ended (user)" in win._log_view.toPlainText()


def test_automation_straight_to_error_reverts_immediately(automation_window):
    win = automation_window
    fake = win._fake_automation
    win._start_automation()
    assert win._start_stop_button.text() == "STOP"

    # A failed probe()/backend.open() jumps IDLE -> ERROR without ever
    # reaching an active stage; that must not be swallowed by the gating.
    fake.set_stage(AutomationStage.ERROR, last_error="OCR unavailable")
    win._refresh_status()
    assert win._start_stop_button.text() == "START"
    assert "automation ended (OCR unavailable)" in win._log_view.toPlainText()


# --------------------------------------------------------------------- i18n


def _select_language(win, code: str) -> None:
    win._language_combo.setCurrentIndex(win._language_combo.findData(code))


def test_language_switch_relabels_the_live_window(window):
    win = window
    assert win._start_stop_button.text() == "START"

    _select_language(win, "zh-TW")

    assert win._tr.language == "zh-TW"
    assert win._start_stop_button.text() == "開始"
    assert win._always_on_top_checkbox.text() == "視窗置頂"
    assert win._panic_checkbox.text() == "緊急停止快速鍵"
    assert win._state_label.text().startswith("狀態：")
    assert win._mode_combo.itemText(win._mode_combo.findData("manual")) == "手動油門固定"
    # Backend availability text is rebuilt, not just re-cased: the ready/
    # unavailable word is the translated one, the reason stays verbatim.
    assert "可用" in win._backend_combo.currentText()

    _select_language(win, "en")
    assert win._start_stop_button.text() == "START"
    assert win._always_on_top_checkbox.text() == "Always on top"


def test_language_selection_persists_to_session_config(window, cfg: Config):
    _select_language(window, "zh-TW")
    assert cfg.get("session", "language") == "zh-TW"

    reloaded = Config.load(cfg._user_path.parent.parent / "config.toml", user_path=cfg._user_path)
    assert reloaded.get("session", "language") == "zh-TW"


def test_language_switch_mid_hold_keeps_the_button_on_stop(window):
    """The toggle's text is language-dependent, so state must come from
    _button_active -- a naive retranslate would reset a running hold's
    button back to START and desync it from the engine."""
    win = window
    fake = win._fake_engine
    win._start_hold()
    fake.set_state(State.HOLDING)
    win._refresh_status()
    assert win._start_stop_button.text() == "STOP"

    _select_language(win, "zh-TW")
    assert win._start_stop_button.text() == "停止"

    # And it still ends correctly, in the new language.
    fake.set_state(State.IDLE, stop_reason="user")
    win._refresh_status()
    assert win._start_stop_button.text() == "開始"


def test_language_switch_does_not_disturb_mode_or_backend_selection(window):
    """setItemText must not re-fire currentIndexChanged: that would rewrite
    [session] mode/backend as a side effect of changing the language."""
    win = window
    win._mode_combo.setCurrentIndex(win._mode_combo.findData("cr"))
    before_mode = win._mode_combo.currentData()
    before_backend = win._backend_combo.currentData()

    _select_language(win, "zh-TW")

    assert win._mode_combo.currentData() == before_mode
    assert win._backend_combo.currentData() == before_backend
    # The CR prerequisite block is translated along with the mode name.
    assert "前置設定" in win._prerequisite_label.text()
    assert "321 498 516" in win._prerequisite_label.text()


def test_unknown_configured_language_starts_in_english(qtbot, cfg: Config, monkeypatch):
    """A hand-edited or downgraded config must not leave the window blank."""
    monkeypatch.setattr(
        main_window_module, "HoldEngine", lambda backend, guards, config: _FakeEngine()
    )
    cfg.set("session", "language", "de")
    win = MainWindow(cfg)
    qtbot.addWidget(win)
    win._status_timer.stop()

    assert win._tr.language == "en"
    assert win._start_stop_button.text() == "START"


def test_always_on_top_toggle_keeps_the_close_button(window):
    """Regression: the app switched off its own window close button.

    ``_apply_always_on_top`` reads the flags back and sets them again, which
    looks like a no-op but is not. Qt gives a plain window its title-bar
    buttons implicitly and ``windowFlags()`` reports only explicit hints, so
    re-setting them makes Qt disable every button not in the set. On top of
    that, PySide6's ``~Qt.WindowStaysOnTopHint`` is a mask truncated above
    bit 24, so ``flags &= ~hint`` cleared WindowCloseButtonHint (0x08000000)
    and every other high bit -- turning always-on-top off left a bare 0x1
    window with no title-bar buttons at all.

    This runs on startup while restoring the saved setting, so the X was
    gone before the window was ever shown.
    """
    from PySide6.QtCore import Qt

    for checked in (True, False, True, False):
        window._apply_always_on_top(checked)
        flags = window.windowFlags()
        assert flags & Qt.WindowCloseButtonHint, (
            f"close button lost with always_on_top={checked}"
        )
        # The hints that share the truncated range must survive too.
        assert flags & Qt.WindowMinimizeButtonHint
        assert bool(flags & Qt.WindowStaysOnTopHint) is checked
