"""ThrottleHold entry point: launches the PySide6 GUI.

OFFLINE / SOLO ONLY -- see README.md before running this against a live
Forza Horizon 6 session.
"""

from __future__ import annotations

import sys

from throttlehold.config import Config


def main(argv: list[str] | None = None) -> int:
    from PySide6.QtWidgets import QApplication

    from throttlehold.gui.main_window import MainWindow

    cfg = Config.load()
    app = QApplication(argv if argv is not None else sys.argv)

    window = MainWindow(cfg)
    # Third strap alongside the engine's own try/finally and atexit
    # registration (tactical plan section 8): Qt's aboutToQuit fires on
    # every quit path the event loop takes, including window-manager
    # close, Alt+F4, and QApplication.quit().
    app.aboutToQuit.connect(window.shutdown)

    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
