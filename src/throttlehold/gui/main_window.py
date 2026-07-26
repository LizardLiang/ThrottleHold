"""PySide6 main window for ThrottleHold.

Wires HoldEngine, both backends, and the three guards into a single
window. The engine's owner thread is the only thread that ever touches a
backend (tactical plan 4.4); this window talks to it exclusively through
``HoldEngine.submit_start/submit_stop/submit_set_level`` (a
``queue.Queue`` the owner thread drains) and reads state through a
polling ``QTimer`` that calls ``HoldEngine.status()`` -- it never reaches
into engine-thread state directly, and the engine never touches a Qt
widget.

Guaranteed release on close/quit: :meth:`closeEvent` and Qt's
``aboutToQuit`` both call :meth:`_shutdown_engine`, which sets the
engine's stop event, joins the owner thread with a timeout, and then
calls ``HoldEngine.release_now()`` unconditionally -- idempotent, so
calling it whether or not the join succeeded is always safe. This is the
GUI-side third strap alongside the engine's own ``try/finally`` and
``atexit`` registration (tactical plan section 8, "stuck throttle" risk).
"""

from __future__ import annotations

import atexit
import threading
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from throttlehold.backends.base import Availability, ThrottleBackend
from throttlehold.automation import AutomationEngine, AutomationStage
from throttlehold.automation_profiles import FarmMode, PROFILES
from throttlehold.backends.scancode_backend import ScancodeBackend
from throttlehold.backends.vgamepad_backend import VgamepadBackend
from throttlehold.config import Config
from throttlehold.engine import EngineStatus, HoldEngine, State
from throttlehold.guards.panic_hotkey import PanicHotkeyGuard
from throttlehold.guards.physical_input import (
    PhysicalInputGuard,
    PynputActivitySource,
    Win32ForegroundSource,
    XInputCtypesSource,
)
from throttlehold.guards.window_watch import WindowWatchGuard
from throttlehold.i18n import Translator, available_languages
from throttlehold.screen import WindowOcrRecognizer

MAX_LOG_LINES = 200

# Named so the two states of the single START/STOP toggle button are
# visibly a pair, instead of two independently-edited magic strings.
_STYLE_IDLE = "font-weight: bold; padding: 10px; background-color: #2e7d32;"
_STYLE_ACTIVE = "font-weight: bold; padding: 10px; background-color: #c62828;"


class _NullXInputSource:
    """Fallback used when constructing XInputCtypesSource itself raises
    (e.g. xinput1_4.dll not present -- rare on Windows 10/11 but the
    codebase already treats this exact failure as expected-absent
    elsewhere, see VgamepadBackend._safe_connected_slots). Reports no
    connected slots, which disables the physical-input guard's gamepad
    half while leaving keyboard/mouse detection unaffected -- degrade,
    never crash the GUI thread."""

    def connected_slots(self) -> frozenset[int]:
        return frozenset()

    def packet_number(self, slot: int) -> int | None:
        return None


class MainWindow(QMainWindow):
    def __init__(self, cfg: Config):
        super().__init__()
        self._cfg = cfg
        self._owner_thread_join_timeout_s = cfg.get("gui", "owner_thread_join_timeout_s")
        # Held (not re-created) so widgets built once can be re-labelled in
        # place when the language changes -- see _retranslate.
        self._tr = Translator(str(cfg.get("session", "language")))
        # Widgets whose text is a fixed catalogue key, registered as they are
        # built so _retranslate does not need to name each one individually.
        self._translated_labels: list[tuple[QLabel, str]] = []
        self._translated_titles: list[tuple[QGroupBox, str]] = []
        self._translated_checks: list[tuple[QCheckBox, str]] = []
        # The START/STOP toggle's own text is language-dependent, so it can no
        # longer be read back to decide which of the two states it is in.
        self._button_active = False
        self.setWindowTitle(self._tr("window.title"))

        # Backends are probed once, on open -- not re-probed at start
        # time (spec: "Backend availability shown before start").
        self._backends: dict[str, ThrottleBackend] = {
            "vgamepad": VgamepadBackend(),
            "scancode": ScancodeBackend(cfg),
        }
        self._availability: dict[str, Availability] = {
            key: self._probe_safely(backend) for key, backend in self._backends.items()
        }

        self._engine: HoldEngine | None = None
        self._automation_engine: AutomationEngine | None = None
        self._owner_thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._physical_guard: PhysicalInputGuard | None = None

        # Explicit hold-intent tracking (see _refresh_status). The button's
        # own text used to be read back as the source of truth for whether
        # a hold was in flight -- that's the underlying design flaw this
        # pair of flags fixes: _start_hold queues its start command via
        # submit_start() (a queue.Queue the owner thread drains once per
        # tick, up to engine.tick_interval_s later), so the very next
        # _status_timer tick (also tick_interval_s) can legitimately still
        # observe State.IDLE before the engine has processed it. Without
        # this, that pre-acknowledgement IDLE reading was misread as "hold
        # ended" a moment after every start.
        self._hold_requested = False
        self._hold_seen_active = False
        # Automation reaches IDLE the same pre-acknowledgement way, and for
        # longer: AutomationEngine.submit_start() only queues, and the owner
        # thread does not set a non-IDLE stage until it drains that command.
        # The same flag pair is therefore required here, not just for holds.
        self._automation_requested = False
        self._automation_seen_active = False

        self._build_ui()
        self._restore_session()

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(max(20, int(cfg.get("engine", "tick_interval_s") * 1000)))
        self._status_timer.timeout.connect(self._refresh_status)
        self._status_timer.start()

    @staticmethod
    def _probe_safely(backend: ThrottleBackend) -> Availability:
        try:
            return backend.probe()
        except Exception as exc:  # probe() must never raise, but guard the GUI anyway
            return Availability(False, f"probe() raised unexpectedly: {exc}")

    # ------------------------------------------------------------ UI build

    def _tr_label(self, key: str) -> QLabel:
        """A QLabel whose text is a catalogue key, registered for retranslation."""

        label = QLabel(self._tr(key), self)
        self._translated_labels.append((label, key))
        return label

    def _tr_groupbox(self, key: str) -> QGroupBox:
        box = QGroupBox(self._tr(key), self)
        self._translated_titles.append((box, key))
        return box

    def _tr_checkbox(self, key: str) -> QCheckBox:
        check = QCheckBox(self._tr(key), self)
        self._translated_checks.append((check, key))
        return check

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        language_row = QHBoxLayout()
        language_row.addWidget(self._tr_label("language.label"))
        self._language_combo = QComboBox(self)
        for code, display in available_languages():
            self._language_combo.addItem(display, code)
        idx = self._language_combo.findData(self._tr.language)
        if idx >= 0:
            self._language_combo.setCurrentIndex(idx)
        self._language_combo.currentIndexChanged.connect(self._on_language_changed)
        language_row.addWidget(self._language_combo)
        layout.addLayout(language_row)

        backend_row = QHBoxLayout()
        backend_row.addWidget(self._tr_label("backend.label"))
        self._backend_combo = QComboBox(self)
        for key in self._backends:
            self._backend_combo.addItem(self._backend_item_text(key), key)
        self._backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        backend_row.addWidget(self._backend_combo)
        layout.addLayout(backend_row)

        mode_row = QHBoxLayout()
        mode_row.addWidget(self._tr_label("mode.label"))
        self._mode_combo = QComboBox(self)
        self._mode_combo.addItem(self._tr("mode.manual"), "manual")
        for mode in (FarmMode.CR, FarmMode.SP, FarmMode.XP):
            self._mode_combo.addItem(self._mode_label(mode.value), mode.value)
        self._mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        mode_row.addWidget(self._mode_combo)
        layout.addLayout(mode_row)
        self._prerequisite_label = QLabel("", self)
        self._prerequisite_label.setWordWrap(True)
        self._prerequisite_label.setStyleSheet("color: #b36b00;")
        layout.addWidget(self._prerequisite_label)

        throttle_row = QHBoxLayout()
        throttle_row.addWidget(self._tr_label("throttle.label"))
        self._throttle_slider = QSlider(Qt.Horizontal, self)
        self._throttle_slider.setRange(0, 100)
        self._throttle_slider.setValue(int(self._cfg.get("session", "throttle_pct")))
        self._throttle_slider.valueChanged.connect(self._on_throttle_changed)
        self._throttle_label = QLabel(f"{self._throttle_slider.value()}%", self)
        throttle_row.addWidget(self._throttle_slider)
        throttle_row.addWidget(self._throttle_label)
        layout.addLayout(throttle_row)

        # Live tuning for the staged event start. These are read at START,
        # so the numbers can be dialled in between cycles without editing
        # the profile or restarting the app.
        self._stages_box = self._tr_groupbox("stages.title")
        stages_layout = QVBoxLayout(self._stages_box)
        self._settle_spin = self._build_stage_spin(
            stages_layout,
            "stages.settle",
            float(self._cfg.get("session", "settle_duration_s")),
            "settle_duration_s",
        )
        self._roll_spin = self._build_stage_spin(
            stages_layout,
            "stages.roll",
            float(self._cfg.get("session", "roll_duration_s")),
            "roll_duration_s",
        )
        self._stage_summary_label = QLabel("", self)
        self._stage_summary_label.setStyleSheet("color: #666;")
        stages_layout.addWidget(self._stage_summary_label)
        layout.addWidget(self._stages_box)

        self._start_stop_button = QPushButton(self._tr("button.start"), self)
        self._start_stop_button.setStyleSheet(_STYLE_IDLE)
        self._start_stop_button.clicked.connect(self._on_start_stop_clicked)
        layout.addWidget(self._start_stop_button)

        status_box = self._tr_groupbox("status.title")
        status_layout = QVBoxLayout(status_box)
        self._state_label = QLabel("", self)
        self._elapsed_label = QLabel("", self)
        self._backend_label = QLabel("", self)
        self._throttle_effective_label = QLabel("", self)
        self._stop_reason_label = QLabel("", self)
        self._automation_stage_label = QLabel("", self)
        self._cycle_label = QLabel("", self)
        self._ocr_label = QLabel("", self)
        self._reset_status_labels()
        for w in (
            self._state_label,
            self._elapsed_label,
            self._backend_label,
            self._throttle_effective_label,
            self._stop_reason_label,
            self._automation_stage_label,
            self._cycle_label,
            self._ocr_label,
        ):
            status_layout.addWidget(w)
        layout.addWidget(status_box)

        guards_box = self._tr_groupbox("guards.title")
        guards_layout = QVBoxLayout(guards_box)
        self._panic_checkbox = self._tr_checkbox("guards.panic")
        self._panic_checkbox.setChecked(bool(self._cfg.get("session", "guard_panic_enabled")))
        self._panic_checkbox.toggled.connect(lambda v: self._save_session_value("guard_panic_enabled", v))
        self._window_checkbox = self._tr_checkbox("guards.window")
        self._window_checkbox.setChecked(bool(self._cfg.get("session", "guard_window_enabled")))
        self._window_checkbox.toggled.connect(lambda v: self._save_session_value("guard_window_enabled", v))
        self._physical_checkbox = self._tr_checkbox("guards.physical")
        self._physical_checkbox.setChecked(bool(self._cfg.get("session", "guard_physical_enabled")))
        self._physical_checkbox.toggled.connect(lambda v: self._save_session_value("guard_physical_enabled", v))
        for w in (self._panic_checkbox, self._window_checkbox, self._physical_checkbox):
            guards_layout.addWidget(w)

        hotkey_row = QHBoxLayout()
        hotkey_row.addWidget(self._tr_label("guards.hotkey_combo"))
        self._hotkey_edit = QLineEdit(self._cfg.get("guards", "panic_hotkey"), self)
        self._hotkey_edit.editingFinished.connect(self._on_hotkey_edited)
        hotkey_row.addWidget(self._hotkey_edit)
        guards_layout.addLayout(hotkey_row)
        layout.addWidget(guards_box)

        self._physical_warning_label = QLabel("", self)
        self._physical_warning_label.setWordWrap(True)
        self._physical_warning_label.setStyleSheet("color: #b36b00;")
        layout.addWidget(self._physical_warning_label)

        # QCheckBox has no setWordWrap (it is not a QLabel), so the long
        # caveat lives in a wrapped QLabel underneath rather than in the
        # checkbox text. Calling setWordWrap here raised AttributeError
        # at startup and is the reason the GUI is now smoke-tested.
        self._always_on_top_checkbox = self._tr_checkbox("always_on_top")
        self._always_on_top_checkbox.setChecked(bool(self._cfg.get("session", "always_on_top")))
        self._always_on_top_checkbox.toggled.connect(self._on_always_on_top_toggled)
        layout.addWidget(self._always_on_top_checkbox)

        always_on_top_note = self._tr_label("always_on_top.note")
        always_on_top_note.setWordWrap(True)
        always_on_top_note.setStyleSheet("color: #777;")
        layout.addWidget(always_on_top_note)

        layout.addWidget(self._tr_label("log.label"))
        self._log_view = QPlainTextEdit(self)
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(MAX_LOG_LINES)
        layout.addWidget(self._log_view)

    def _restore_session(self) -> None:
        backend_key = self._cfg.get("session", "backend")
        idx = self._backend_combo.findData(backend_key)
        if idx >= 0:
            self._backend_combo.setCurrentIndex(idx)
        mode_key = self._cfg.get("session", "mode")
        mode_idx = self._mode_combo.findData(mode_key)
        if mode_idx >= 0:
            self._mode_combo.setCurrentIndex(mode_idx)
        self._on_mode_changed(self._mode_combo.currentIndex())
        self._refresh_stage_summary()
        self._apply_always_on_top(self._always_on_top_checkbox.isChecked())
        self._update_slider_for_backend()

    # ------------------------------------------------------- backend/throttle

    def _current_backend_key(self) -> str:
        return self._backend_combo.currentData()

    def _on_backend_changed(self, _index: int) -> None:
        self._update_slider_for_backend()
        self._save_session_value("backend", self._current_backend_key())

    def _on_mode_changed(self, _index: int) -> None:
        mode = self._mode_combo.currentData()
        self._save_session_value("mode", mode)
        self._refresh_prerequisite()
        # Only the handbrake profiles have a staged start to tune.
        staged = mode != "manual" and PROFILES[FarmMode(mode)].handbrake
        self._stages_box.setVisible(staged)
        self._update_slider_for_backend()

    # ---------------------------------------------------------------- i18n

    def _backend_item_text(self, key: str) -> str:
        avail = self._availability[key]
        state = self._tr("backend.ready" if avail.ok else "backend.unavailable")
        return self._tr(
            "backend.item",
            name=self._backends[key].name,
            state=state,
            reason=avail.reason,
        )

    def _mode_label(self, mode: str) -> str:
        """Translated mode name, falling back to the profile's own label.

        A mode added to ``PROFILES`` without a catalogue entry still shows
        its real name rather than a raw ``mode.<x>`` key.
        """

        key = f"mode.{mode}"
        text = self._tr(key)
        return PROFILES[FarmMode(mode)].label if text == key else text

    def _prerequisite_text(self, mode: str) -> str:
        key = f"prerequisite.{mode}"
        text = self._tr(key)
        return PROFILES[FarmMode(mode)].prerequisite if text == key else text

    def _refresh_prerequisite(self) -> None:
        mode = self._mode_combo.currentData()
        if mode == "manual":
            self._prerequisite_label.setText("")
            return
        self._prerequisite_label.setText(
            self._tr(
                "prerequisite.heading",
                label=self._mode_label(mode),
                body=self._prerequisite_text(mode),
            )
        )

    def _on_language_changed(self, _index: int) -> None:
        code = self._language_combo.currentData()
        self._tr.set_language(str(code))
        # Persist the *resolved* language, not the raw selection, so an
        # unknown code can never be written back into the user's config.
        self._save_session_value("language", self._tr.language)
        self._retranslate()

    def _retranslate(self) -> None:
        """Re-label every already-built widget in the current language.

        Rebuilding the window instead would drop the event log and lose any
        in-flight engine wiring, so the language switch is deliberately a
        text-only pass over existing widgets.
        """

        self.setWindowTitle(self._tr("window.title"))
        for label, key in self._translated_labels:
            label.setText(self._tr(key))
        for box, key in self._translated_titles:
            box.setTitle(self._tr(key))
        for check, key in self._translated_checks:
            check.setText(self._tr(key))
        # setItemText does not emit currentIndexChanged, so re-labelling the
        # combos cannot re-trigger _on_backend_changed/_on_mode_changed (and
        # the session writes they perform).
        for index in range(self._backend_combo.count()):
            self._backend_combo.setItemText(
                index, self._backend_item_text(self._backend_combo.itemData(index))
            )
        for index in range(self._mode_combo.count()):
            mode = self._mode_combo.itemData(index)
            text = self._tr("mode.manual") if mode == "manual" else self._mode_label(mode)
            self._mode_combo.setItemText(index, text)
        self._refresh_prerequisite()
        self._refresh_stage_summary()
        self._set_button_active(self._button_active)
        # Live values are re-rendered by the next _refresh_status tick; this
        # covers the idle case, where no tick will run to overwrite them.
        self._reset_status_labels()

    def _reset_status_labels(self) -> None:
        self._state_label.setText(self._tr("status.state", value=self._tr.enum_value("idle")))
        self._elapsed_label.setText(self._tr("status.elapsed", value="0.0"))
        self._backend_label.setText(self._tr("status.backend", value="--"))
        self._throttle_effective_label.setText(
            self._tr("status.effective_throttle", value="0%")
        )
        self._stop_reason_label.setText(self._tr("status.stop_reason", value="--"))
        self._automation_stage_label.setText(self._tr("status.automation_stage", value="--"))
        self._cycle_label.setText(self._tr("status.cycles", value="0"))
        self._ocr_label.setText(self._tr("status.ocr", confidence="--", text=""))

    def _set_button_active(self, active: bool) -> None:
        """Set the toggle to its STOP (active) or START (idle) appearance.

        The button's own text is language-dependent and therefore no longer
        readable as state -- ``_button_active`` is the single source of truth
        both the click handler and :meth:`_retranslate` work from.
        """

        self._button_active = active
        self._start_stop_button.setText(self._tr("button.stop" if active else "button.start"))
        self._start_stop_button.setStyleSheet(_STYLE_ACTIVE if active else _STYLE_IDLE)

    def _build_stage_spin(
        self, parent_layout, label_key: str, value: float, session_key: str
    ) -> QDoubleSpinBox:
        row = QHBoxLayout()
        row.addWidget(self._tr_label(label_key))
        spin = QDoubleSpinBox(self)
        # Steps match the engine's poll tick: the stage boundaries are
        # compared once per tick, so anything finer than that cannot be
        # expressed and would only look like it applied.
        step = float(self._cfg.get("automation", "poll_interval_s"))
        spin.setRange(0.0, 10.0)
        spin.setSingleStep(step)
        spin.setDecimals(2)
        spin.setSuffix(" s")
        spin.setValue(value)
        spin.valueChanged.connect(
            lambda v, key=session_key: self._on_stage_changed(key, v)
        )
        row.addWidget(spin)
        parent_layout.addLayout(row)
        return spin

    def _on_stage_changed(self, session_key: str, value: float) -> None:
        self._save_session_value(session_key, value)
        self._refresh_stage_summary()

    def _refresh_stage_summary(self) -> None:
        settle = self._settle_spin.value()
        roll = self._roll_spin.value()
        self._stage_summary_label.setText(
            self._tr(
                "stages.summary",
                settle=f"{settle:.2f}",
                handbrake=f"{settle + roll:.2f}",
            )
        )

    def _update_slider_for_backend(self) -> None:
        key = self._current_backend_key()
        backend = self._backends.get(key)
        automated = hasattr(self, "_mode_combo") and self._mode_combo.currentData() != "manual"
        if automated:
            self._throttle_slider.setEnabled(False)
        elif backend is not None and not backend.supports_analog:
            self._throttle_slider.setEnabled(False)
            self._throttle_slider.setValue(100)
        else:
            idle = self._engine is None or self._engine.state in (State.IDLE, State.ERROR)
            self._throttle_slider.setEnabled(idle)

    def _on_throttle_changed(self, value: int) -> None:
        self._throttle_label.setText(f"{value}%")
        self._save_session_value("throttle_pct", value)
        if self._engine is not None and hasattr(self._engine, "submit_set_level"):
            self._engine.submit_set_level(value / 100.0)

    def _on_hotkey_edited(self) -> None:
        self._cfg.set("guards", "panic_hotkey", self._hotkey_edit.text())
        self._cfg.save()

    def _save_session_value(self, key: str, value) -> None:
        self._cfg.set("session", key, value)
        self._cfg.save()

    # ------------------------------------------------------------- start/stop

    def _on_start_stop_clicked(self) -> None:
        if self._automation_engine is not None and self._automation_engine.stage not in (
            AutomationStage.IDLE,
            AutomationStage.ERROR,
        ):
            self._automation_engine.submit_stop("user")
            self._append_log("automation stop requested (user)")
            return
        # ERROR (a failed backend.open()) is treated like IDLE here: the
        # engine already accepts a fresh "start" command from ERROR
        # (engine.py's _handle_command), so the button must route back to
        # _start_hold rather than to _stop_hold (whose submit_stop is a
        # no-op outside ARMED/HOLDING and would leave the button stuck on
        # "STOP" forever after one transient backend failure).
        if self._engine is not None and self._engine.state not in (State.IDLE, State.ERROR):
            self._stop_hold("user")
        else:
            if self._mode_combo.currentData() == "manual":
                self._start_hold()
            else:
                self._start_automation()

    def _start_automation(self) -> None:
        key = self._current_backend_key()
        backend = self._backends[key]
        if not self._availability[key].ok:
            self._append_log(f"cannot start: backend '{key}' unavailable")
            return
        if not getattr(backend, "supports_automation", False):
            self._append_log("automation requires the vgamepad backend")
            return
        self._teardown_current_engine()
        profile = PROFILES[FarmMode(self._mode_combo.currentData())]
        # The GUI owns the stage timings once automation starts; the profile
        # values are only the defaults the spinboxes were seeded with.
        if profile.handbrake:
            profile = replace(
                profile,
                settle_duration_s=self._settle_spin.value(),
                roll_duration_s=self._roll_spin.value(),
            )
        self._automation_engine = AutomationEngine(
            backend,
            self._build_enabled_guards(),
            WindowOcrRecognizer(self._cfg),
            self._cfg,
        )
        self._stop_event = threading.Event()
        self._owner_thread = threading.Thread(
            target=self._automation_engine.run,
            args=(self._stop_event,),
            daemon=True,
            name="throttlehold-automation",
        )
        self._owner_thread.start()
        self._automation_engine.submit_start(profile)
        self._automation_requested = True
        self._automation_seen_active = False
        self._set_button_active(True)
        self._append_log(f"automation started ({profile.mode.value}, backend={backend.name})")

    def _start_hold(self) -> None:
        key = self._current_backend_key()
        avail = self._availability[key]
        if not avail.ok:
            self._append_log(f"cannot start: backend '{key}' unavailable ({avail.reason})")
            return

        # Retire any previous hold's owner thread before starting a new
        # one. By this point self._engine (if any) is already IDLE/ERROR
        # -- _on_start_stop_clicked only reaches _start_hold in that case
        # -- so its guards have already run their own stop() via the
        # normal tick-loop transition; this just stops the now-idle
        # thread from spinning forever and releases its atexit slot,
        # rather than leaving it running while a second owner thread is
        # created alongside it every restart.
        self._teardown_current_engine()

        backend = self._backends[key]
        guards = self._build_enabled_guards()

        self._engine = HoldEngine(backend, guards, self._cfg)
        self._stop_event = threading.Event()
        self._owner_thread = threading.Thread(
            target=self._engine.run, args=(self._stop_event,), daemon=True, name="throttlehold-engine"
        )
        self._owner_thread.start()

        throttle_pct = self._throttle_slider.value()
        self._engine.submit_start(throttle_pct / 100.0)
        self._hold_requested = True
        self._hold_seen_active = False
        self._set_button_active(True)
        self._update_slider_for_backend()
        self._append_log(f"hold started (backend={backend.name}, throttle={throttle_pct}%)")

    def _stop_hold(self, reason: str) -> None:
        if self._engine is not None:
            self._engine.submit_stop(reason)
        self._append_log(f"hold stop requested ({reason})")

    def _build_enabled_guards(self) -> list:
        guards: list = []
        self._physical_guard = None

        if self._panic_checkbox.isChecked():
            self._cfg.set("guards", "panic_hotkey", self._hotkey_edit.text())
            guards.append(PanicHotkeyGuard(self._cfg))
        if self._window_checkbox.isChecked():
            guards.append(WindowWatchGuard(self._cfg))
        if self._physical_checkbox.isChecked():
            window_substring = self._cfg.get("guards", "window_title_substring")
            try:
                xinput_source = XInputCtypesSource()
            except Exception as exc:  # e.g. xinput1_4.dll not present
                self._append_log(
                    f"physical-input guard: XInput unavailable ({exc}) -- gamepad-takeover "
                    "detection disabled, keyboard/mouse detection stays active"
                )
                xinput_source = _NullXInputSource()
            guard = PhysicalInputGuard(
                self._cfg,
                PynputActivitySource(),
                xinput_source,
                Win32ForegroundSource(window_substring),
            )
            self._physical_guard = guard
            guards.append(guard)

        return guards

    # --------------------------------------------------------- status polling

    def _refresh_status(self) -> None:
        if self._automation_engine is not None:
            status = self._automation_engine.status()
            stage_text = self._tr.enum_value(status.stage.value)
            self._state_label.setText(self._tr("status.state", value=stage_text))
            self._elapsed_label.setText(
                self._tr("status.elapsed", value=f"{status.elapsed_s:.1f}")
            )
            self._backend_label.setText(
                self._tr("status.backend", value=self._current_backend_key())
            )
            self._throttle_effective_label.setText(
                self._tr(
                    "status.effective_throttle", value=self._tr("status.profile_controlled")
                )
            )
            self._stop_reason_label.setText(
                self._tr("status.stop_reason", value=status.stop_reason or "--")
            )
            self._automation_stage_label.setText(
                self._tr("status.automation_stage", value=stage_text)
            )
            self._cycle_label.setText(self._tr("status.cycles", value=status.cycle_count))
            self._ocr_label.setText(
                self._tr(
                    "status.ocr",
                    confidence=f"{status.ocr_confidence:.0%}",
                    text=status.detected_text[:80] or "--",
                )
            )
            if status.stage not in (AutomationStage.IDLE, AutomationStage.ERROR):
                self._automation_seen_active = True
            # Mirror the hold gating above: a bare IDLE reading only means
            # "automation ended" once a non-IDLE stage has actually been
            # observed. Reverting on the pre-acknowledgement IDLE put the
            # button back to START a moment after every start. ERROR always
            # ends it -- a failed backend.open()/probe() jumps IDLE -> ERROR
            # without ever passing through an active stage.
            if self._automation_requested and status.stage in (
                AutomationStage.IDLE,
                AutomationStage.ERROR,
            ):
                if status.stage == AutomationStage.ERROR or self._automation_seen_active:
                    self._automation_requested = False
                    self._automation_seen_active = False
                    self._set_button_active(False)
                    detail = status.last_error or status.stop_reason or "unknown"
                    self._append_log(f"automation ended ({detail})")
                    self._update_slider_for_backend()
            return
        if self._engine is None:
            return
        status = self._engine.status()
        self._apply_status(status)

        if status.state in (State.ARMED, State.HOLDING, State.RELEASING):
            self._hold_seen_active = True

        # Gate on the explicit _hold_requested intent flag rather than
        # inferring "a hold is in flight" from the button's own label
        # (source of the original race, see _hold_requested's docstring
        # note above). A State.ERROR reading always ends the hold
        # immediately -- HoldEngine._do_start's exception path can jump
        # straight from a queued IDLE to ERROR without ever passing
        # through ARMED, so that must not wait for _hold_seen_active. A
        # plain State.IDLE reading only counts as "hold ended" once the
        # engine has actually been observed active at least once since
        # the start request; until then it's just the queued start
        # command not yet drained, and the button must stay on STOP.
        if self._hold_requested and status.state in (State.IDLE, State.ERROR):
            if status.state == State.ERROR or self._hold_seen_active:
                self._hold_requested = False
                self._hold_seen_active = False
                self._set_button_active(False)
                if status.state == State.ERROR:
                    self._append_log(f"hold ended (backend error: {status.last_error or 'unknown'})")
                else:
                    self._append_log(f"hold ended (reason: {status.stop_reason or 'unknown'})")
                self._update_slider_for_backend()

        if self._physical_guard is not None and self._physical_guard.warning:
            self._physical_warning_label.setText(self._physical_guard.warning)
        else:
            self._physical_warning_label.setText("")

    def _apply_status(self, status: EngineStatus) -> None:
        self._state_label.setText(
            self._tr("status.state", value=self._tr.enum_value(status.state.value))
        )
        self._elapsed_label.setText(self._tr("status.elapsed", value=f"{status.elapsed_s:.1f}"))
        self._backend_label.setText(self._tr("status.backend", value=status.backend_name))
        self._throttle_effective_label.setText(
            self._tr(
                "status.effective_throttle",
                value=f"{status.effective_throttle * 100:.0f}%",
            )
        )
        self._stop_reason_label.setText(
            self._tr("status.stop_reason", value=status.stop_reason or "--")
        )

    def _append_log(self, message: str) -> None:
        self._log_view.appendPlainText(message)

    # ------------------------------------------------------------ always-on-top

    def _on_always_on_top_toggled(self, checked: bool) -> None:
        self._apply_always_on_top(checked)
        self._save_session_value("always_on_top", checked)

    def _apply_always_on_top(self, checked: bool) -> None:
        flags = self.windowFlags()
        if checked:
            flags |= Qt.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.show()

    # ---------------------------------------------------- guaranteed release

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override signature
        self._shutdown_engine()
        super().closeEvent(event)

    def shutdown(self) -> None:
        """Public hook for Qt's ``aboutToQuit`` (wired in __main__.py)."""
        self._shutdown_engine()

    def _shutdown_engine(self) -> None:
        self._teardown_current_engine()

    def _teardown_current_engine(self) -> None:
        """Stop, join, and retire the current engine/owner-thread pair, if
        any. Shared by app shutdown (closeEvent/aboutToQuit) and by
        _start_hold (which calls this before creating a new engine, so a
        previous hold's thread is never left spinning alongside a new
        one -- see _start_hold's comment)."""

        active_engine = self._automation_engine or self._engine
        if active_engine is None:
            return
        if self._stop_event is not None:
            self._stop_event.set()
        if self._owner_thread is not None and self._owner_thread.is_alive():
            self._owner_thread.join(timeout=self._owner_thread_join_timeout_s)
        # release_now() is idempotent -- safe to call unconditionally even
        # if the owner thread's own try/finally already released, or if
        # the join above timed out and the thread is still winding down.
        active_engine.release_now()
        # Retire this engine's atexit registration (engine.py registers
        # atexit.register(self.release_now) per instance) -- without
        # this, every start/stop/restart cycle over a long unattended
        # session would accumulate one more permanently-registered
        # callback (and keep the retired HoldEngine/guards alive forever
        # via that registration) for no benefit, since this method just
        # called the equivalent release_now() explicitly.
        atexit.unregister(active_engine.release_now)
        self._engine = None
        self._automation_engine = None
        self._owner_thread = None
        self._stop_event = None
