"""Game-window watchdog guard.

Fires "game window lost" when no visible window title contains the
configured substring (``guards.window_title_substring`` in config.toml,
same key convention as MapFinder's ``[capture] window_title_substring``).
Polled at ``guards.window_poll_interval_s`` rather than every engine
tick -- ``EnumWindows`` is not free, and 0.5s is fast enough to catch an
alt-F4 promptly without wasting cycles on every 0.05s tick.
"""

from __future__ import annotations

import time
from typing import Callable, Protocol

from throttlehold.config import Config


class WindowFinder(Protocol):
    def any_window_matches(self, substring: str) -> bool: ...


class Win32WindowFinder:
    """Production finder using win32gui.EnumWindows."""

    def any_window_matches(self, substring: str) -> bool:
        import win32gui

        needle = substring.lower()
        found = False

        def _callback(hwnd, _extra):
            nonlocal found
            if found:
                return True
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd)
                if needle in title.lower():
                    found = True
            return True

        win32gui.EnumWindows(_callback, None)
        return found


class WindowWatchGuard:
    """Guard: fires "game window lost" if the game window disappears."""

    name = "window_watch"

    def __init__(
        self,
        cfg: Config,
        finder: WindowFinder | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._substring = cfg.get("guards", "window_title_substring")
        self._poll_interval_s = cfg.get("guards", "window_poll_interval_s")
        self._finder = finder if finder is not None else Win32WindowFinder()
        self._clock = clock
        self._last_poll_time: float | None = None

    def start(self) -> None:
        self._last_poll_time = None

    def poll(self) -> str | None:
        now = self._clock()
        if self._last_poll_time is not None and (now - self._last_poll_time) < self._poll_interval_s:
            return None
        self._last_poll_time = now
        if not self._finder.any_window_matches(self._substring):
            return "game window lost"
        return None

    def stop(self) -> None:
        self._last_poll_time = None
