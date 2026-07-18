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

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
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
        self.setWindowTitle("ThrottleHold")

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
        self._owner_thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._physical_guard: PhysicalInputGuard | None = None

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

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        backend_row = QHBoxLayout()
        backend_row.addWidget(QLabel("Backend:"))
        self._backend_combo = QComboBox(self)
        for key, backend in self._backends.items():
            avail = self._availability[key]
            state = "ready" if avail.ok else "unavailable"
            self._backend_combo.addItem(f"{backend.name} — {state}: {avail.reason}", key)
        self._backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        backend_row.addWidget(self._backend_combo)
        layout.addLayout(backend_row)

        throttle_row = QHBoxLayout()
        throttle_row.addWidget(QLabel("Throttle:"))
        self._throttle_slider = QSlider(Qt.Horizontal, self)
        self._throttle_slider.setRange(0, 100)
        self._throttle_slider.setValue(int(self._cfg.get("session", "throttle_pct")))
        self._throttle_slider.valueChanged.connect(self._on_throttle_changed)
        self._throttle_label = QLabel(f"{self._throttle_slider.value()}%", self)
        throttle_row.addWidget(self._throttle_slider)
        throttle_row.addWidget(self._throttle_label)
        layout.addLayout(throttle_row)

        self._start_stop_button = QPushButton("START", self)
        self._start_stop_button.setStyleSheet(_STYLE_IDLE)
        self._start_stop_button.clicked.connect(self._on_start_stop_clicked)
        layout.addWidget(self._start_stop_button)

        status_box = QGroupBox("Status", self)
        status_layout = QVBoxLayout(status_box)
        self._state_label = QLabel("state: idle", self)
        self._elapsed_label = QLabel("elapsed: 0.0s", self)
        self._backend_label = QLabel("backend: --", self)
        self._throttle_effective_label = QLabel("effective throttle: 0%", self)
        self._stop_reason_label = QLabel("last stop reason: --", self)
        for w in (
            self._state_label,
            self._elapsed_label,
            self._backend_label,
            self._throttle_effective_label,
            self._stop_reason_label,
        ):
            status_layout.addWidget(w)
        layout.addWidget(status_box)

        guards_box = QGroupBox("Guards", self)
        guards_layout = QVBoxLayout(guards_box)
        self._panic_checkbox = QCheckBox("Panic hotkey", self)
        self._panic_checkbox.setChecked(bool(self._cfg.get("session", "guard_panic_enabled")))
        self._panic_checkbox.toggled.connect(lambda v: self._save_session_value("guard_panic_enabled", v))
        self._window_checkbox = QCheckBox("Game window watchdog", self)
        self._window_checkbox.setChecked(bool(self._cfg.get("session", "guard_window_enabled")))
        self._window_checkbox.toggled.connect(lambda v: self._save_session_value("guard_window_enabled", v))
        self._physical_checkbox = QCheckBox("Physical input takeover", self)
        self._physical_checkbox.setChecked(bool(self._cfg.get("session", "guard_physical_enabled")))
        self._physical_checkbox.toggled.connect(lambda v: self._save_session_value("guard_physical_enabled", v))
        for w in (self._panic_checkbox, self._window_checkbox, self._physical_checkbox):
            guards_layout.addWidget(w)

        hotkey_row = QHBoxLayout()
        hotkey_row.addWidget(QLabel("Panic hotkey combo:"))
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
        self._always_on_top_checkbox = QCheckBox("Always on top", self)
        self._always_on_top_checkbox.setChecked(bool(self._cfg.get("session", "always_on_top")))
        self._always_on_top_checkbox.toggled.connect(self._on_always_on_top_toggled)
        layout.addWidget(self._always_on_top_checkbox)

        _always_on_top_note = QLabel(
            "Borderless windowed only — exclusive fullscreen will cover this window. The virtual "
            "gamepad backend and the panic hotkey both keep working without it being visible.",
            self,
        )
        _always_on_top_note.setWordWrap(True)
        _always_on_top_note.setStyleSheet("color: #777;")
        layout.addWidget(_always_on_top_note)

        layout.addWidget(QLabel("Event log:", self))
        self._log_view = QPlainTextEdit(self)
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(MAX_LOG_LINES)
        layout.addWidget(self._log_view)

    def _restore_session(self) -> None:
        backend_key = self._cfg.get("session", "backend")
        idx = self._backend_combo.findData(backend_key)
        if idx >= 0:
            self._backend_combo.setCurrentIndex(idx)
        self._apply_always_on_top(self._always_on_top_checkbox.isChecked())
        self._update_slider_for_backend()

    # ------------------------------------------------------- backend/throttle

    def _current_backend_key(self) -> str:
        return self._backend_combo.currentData()

    def _on_backend_changed(self, _index: int) -> None:
        self._update_slider_for_backend()
        self._save_session_value("backend", self._current_backend_key())

    def _update_slider_for_backend(self) -> None:
        key = self._current_backend_key()
        backend = self._backends.get(key)
        if backend is not None and not backend.supports_analog:
            self._throttle_slider.setEnabled(False)
            self._throttle_slider.setValue(100)
        else:
            idle = self._engine is None or self._engine.state in (State.IDLE, State.ERROR)
            self._throttle_slider.setEnabled(idle)

    def _on_throttle_changed(self, value: int) -> None:
        self._throttle_label.setText(f"{value}%")
        self._save_session_value("throttle_pct", value)
        if self._engine is not None:
            self._engine.submit_set_level(value / 100.0)

    def _on_hotkey_edited(self) -> None:
        self._cfg.set("guards", "panic_hotkey", self._hotkey_edit.text())
        self._cfg.save()

    def _save_session_value(self, key: str, value) -> None:
        self._cfg.set("session", key, value)
        self._cfg.save()

    # ------------------------------------------------------------- start/stop

    def _on_start_stop_clicked(self) -> None:
        # ERROR (a failed backend.open()) is treated like IDLE here: the
        # engine already accepts a fresh "start" command from ERROR
        # (engine.py's _handle_command), so the button must route back to
        # _start_hold rather than to _stop_hold (whose submit_stop is a
        # no-op outside ARMED/HOLDING and would leave the button stuck on
        # "STOP" forever after one transient backend failure).
        if self._engine is not None and self._engine.state not in (State.IDLE, State.ERROR):
            self._stop_hold("user")
        else:
            self._start_hold()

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
        self._start_stop_button.setText("STOP")
        self._start_stop_button.setStyleSheet(_STYLE_ACTIVE)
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
        if self._engine is None:
            return
        status = self._engine.status()
        self._apply_status(status)

        if status.state in (State.IDLE, State.ERROR) and self._start_stop_button.text() == "STOP":
            self._start_stop_button.setText("START")
            self._start_stop_button.setStyleSheet(_STYLE_IDLE)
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
        self._state_label.setText(f"state: {status.state.value}")
        self._elapsed_label.setText(f"elapsed: {status.elapsed_s:.1f}s")
        self._backend_label.setText(f"backend: {status.backend_name}")
        self._throttle_effective_label.setText(f"effective throttle: {status.effective_throttle * 100:.0f}%")
        self._stop_reason_label.setText(f"last stop reason: {status.stop_reason or '--'}")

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

        if self._engine is None:
            return
        if self._stop_event is not None:
            self._stop_event.set()
        if self._owner_thread is not None and self._owner_thread.is_alive():
            self._owner_thread.join(timeout=self._owner_thread_join_timeout_s)
        # release_now() is idempotent -- safe to call unconditionally even
        # if the owner thread's own try/finally already released, or if
        # the join above timed out and the thread is still winding down.
        self._engine.release_now()
        # Retire this engine's atexit registration (engine.py registers
        # atexit.register(self.release_now) per instance) -- without
        # this, every start/stop/restart cycle over a long unattended
        # session would accumulate one more permanently-registered
        # callback (and keep the retired HoldEngine/guards alive forever
        # via that registration) for no benefit, since this method just
        # called the equivalent release_now() explicitly.
        atexit.unregister(self._engine.release_now)
        self._engine = None
        self._owner_thread = None
        self._stop_event = None
