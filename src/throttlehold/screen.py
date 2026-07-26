"""Visible-window capture and OCR used by farming automation.

The recognizer is deliberately optional and lazy. Manual throttle hold remains
usable when OCR dependencies are not installed or the game is not running.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from throttlehold.config import Config


_DPI_AWARENESS_SET = False


def ensure_dpi_awareness() -> None:
    """Opt this process into physical-pixel coordinates. Idempotent.

    Without this, a process running under display scaling is handed
    *logical* pixels by ``GetClientRect`` while ``ImageGrab`` returns
    *physical* ones. On a 2560x1440 screen at 125% the client rect reads
    2048x1152, so every capture silently grabs only the top-left 80% of the
    game window -- the right and bottom fifths, including the credit
    balance and parts of the HUD, are cropped away before OCR ever sees
    them. The failure is invisible: the capture succeeds, it is just
    missing the part of the screen the caller wanted.

    Must run before anything measures a window. Safe to call repeatedly and
    from any thread.

    Each step below is checked by *return value*, not merely by "it did not
    raise". ``SetProcessDpiAwarenessContext`` in particular returns FALSE
    rather than raising when handed a badly marshalled handle, so treating
    a completed call as success leaves the process still DPI-unaware while
    looking like it succeeded.
    """

    import ctypes

    global _DPI_AWARENESS_SET
    if _DPI_AWARENESS_SET:
        return

    try:  # Per-monitor v2 (Win10 1703+). Returns BOOL; the argument is a
        # HANDLE, so it must be widened explicitly or it is truncated to 32
        # bits on 64-bit Python and rejected.
        set_context = ctypes.windll.user32.SetProcessDpiAwarenessContext
        set_context.restype = ctypes.c_bool
        set_context.argtypes = [ctypes.c_void_p]
        if set_context(ctypes.c_void_p(-4)):
            _DPI_AWARENESS_SET = True
            return
    except Exception:
        pass
    try:  # Windows 8.1+: 2 == PROCESS_PER_MONITOR_DPI_AWARE. HRESULT, so
        # S_OK is 0; E_ACCESSDENIED means awareness was already set by an
        # earlier call or a manifest, which is equally fine.
        result = ctypes.windll.shcore.SetProcessDpiAwareness(2)
        if result in (0, 0x80070005):
            _DPI_AWARENESS_SET = True
            return
    except Exception:
        pass
    try:  # Vista+ system-wide awareness. BOOL; also FALSE if already set.
        ctypes.windll.user32.SetProcessDPIAware()
        _DPI_AWARENESS_SET = True
    except Exception:
        pass


@dataclass(frozen=True)
class ScreenObservation:
    text: str
    confidence: float

    @property
    def normalized(self) -> str:
        return re.sub(r"\s+", "", self.text).upper()

    def contains_any(self, tokens: tuple[str, ...]) -> bool:
        haystack = self.normalized
        return any(re.sub(r"\s+", "", token).upper() in haystack for token in tokens)


class ScreenRecognizer(Protocol):
    def probe(self) -> tuple[bool, str]: ...

    def observe(self) -> ScreenObservation: ...


class WindowOcrRecognizer:
    """Capture the visible Forza client rectangle and run RapidOCR."""

    def __init__(self, cfg: Config):
        self._title = str(cfg.get("guards", "window_title_substring")).casefold()
        self._ocr = None

    def probe(self) -> tuple[bool, str]:
        try:
            import numpy  # noqa: F401
            from PIL import ImageGrab  # noqa: F401
            from rapidocr import RapidOCR  # noqa: F401
            import win32gui  # noqa: F401
        except Exception as exc:
            return False, f"OCR unavailable ({exc})"
        return True, "ready"

    def _find_window(self) -> int:
        import win32gui

        matches: list[int] = []

        def callback(hwnd: int, _extra) -> bool:
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd).casefold()
                if self._title in title:
                    matches.append(hwnd)
            return True

        win32gui.EnumWindows(callback, None)
        if not matches:
            raise RuntimeError("Forza window not found")
        return matches[0]

    def observe(self) -> ScreenObservation:
        import numpy as np
        import win32gui
        from PIL import ImageGrab
        from rapidocr import RapidOCR

        # The rectangle read below is only correct in physical pixels; see
        # ensure_dpi_awareness(). Under scaling, without this the right and
        # bottom fifths of the frame never reach OCR.
        ensure_dpi_awareness()
        hwnd = self._find_window()
        left, top = win32gui.ClientToScreen(hwnd, (0, 0))
        rect = win32gui.GetClientRect(hwnd)
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        if width <= 0 or height <= 0:
            raise RuntimeError("Forza client area is minimized or empty")
        image = ImageGrab.grab((left, top, left + width, top + height), all_screens=True)
        if self._ocr is None:
            self._ocr = RapidOCR()
        result = self._ocr(np.asarray(image))
        if hasattr(result, "txts"):
            texts = tuple(result.txts or ())
            scores = tuple(result.scores or ())
        else:  # Compatibility with RapidOCR 2.x return values.
            rows, _elapsed = result
            texts = tuple(str(row[1]) for row in (rows or ()))
            scores = tuple(float(row[2]) for row in (rows or ()))
        if not texts:
            return ScreenObservation("", 0.0)
        text = "\n".join(texts)
        confidence = sum(float(score) for score in scores) / len(scores)
        return ScreenObservation(text, confidence)


def _find_game_window(title_substring: str) -> int | None:
    import win32gui

    needle = title_substring.casefold()
    matches: list[int] = []

    def callback(hwnd: int, _extra) -> bool:
        if win32gui.IsWindowVisible(hwnd) and needle in win32gui.GetWindowText(hwnd).casefold():
            matches.append(hwnd)
        return True

    win32gui.EnumWindows(callback, None)
    return matches[0] if matches else None


def focus_game_window(title_substring: str) -> bool:
    """Raise the game window and report whether it actually took focus.

    Windows refuses a bare ``SetForegroundWindow`` from a process that does not
    own the foreground, which is why a naive call appears to succeed while
    focus never moves. Attaching to the current foreground thread's input queue
    lifts that restriction. The return value is the *verified* state read back
    from ``GetForegroundWindow`` -- never assume the call worked, because the
    caller types on the keyboard based on this answer.
    """
    try:
        import win32con
        import win32gui
        import win32process
    except Exception:
        return False
    try:
        hwnd = _find_game_window(title_substring)
        if hwnd is None:
            return False
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        foreground = win32gui.GetForegroundWindow()
        target_thread = win32process.GetWindowThreadProcessId(hwnd)[0]
        current_thread = win32api_thread_id()
        foreground_thread = (
            win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        )
        attached = False
        if foreground_thread and foreground_thread != current_thread:
            attached = bool(
                win32process.AttachThreadInput(current_thread, foreground_thread, True)
            )
        try:
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached:
                win32process.AttachThreadInput(current_thread, foreground_thread, False)
    except Exception:
        return False
    return is_game_foreground(title_substring)


def win32api_thread_id() -> int:
    import win32api

    return win32api.GetCurrentThreadId()


def is_game_foreground(title_substring: str) -> bool:
    """True only if the game currently owns keyboard focus.

    The share-code injector types through ``keybd_event``, which is delivered
    to whatever window is focused -- not to the game specifically. Callers must
    check this first and refuse to type otherwise, or the code (and its
    clearing backspaces and Enter) is injected into the user's own foreground
    window. Never steal focus to satisfy this: yanking the desktop around
    under someone mid-task is worse than refusing to run.
    """
    try:
        import win32gui
    except Exception:
        return False
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return False
        return title_substring.casefold() in win32gui.GetWindowText(hwnd).casefold()
    except Exception:
        return False


class ScriptedRecognizer:
    """Deterministic recognizer for unit tests."""

    def __init__(self, observations: list[ScreenObservation] | None = None):
        self.observations = list(observations or [])
        self.last = ScreenObservation("", 1.0)

    def probe(self) -> tuple[bool, str]:
        return True, "scripted"

    def observe(self) -> ScreenObservation:
        if self.observations:
            self.last = self.observations.pop(0)
        return self.last
