"""Global panic hotkey guard.

Production source is ``pynput.keyboard.GlobalHotKeys``, which works while
the game holds foreground focus (it hooks at the OS level, not through
window messages) and while ThrottleHold's own GUI does not have focus.
The hotkey combo is configured in ``config.toml`` (``guards.panic_hotkey``).
"""

from __future__ import annotations

import threading
from typing import Callable, Protocol

from throttlehold.config import Config


class HotkeySource(Protocol):
    """Edge-triggered: :meth:`pressed` returns True at most once per
    activation, then False until the hotkey fires again."""

    def start(self) -> None: ...

    def pressed(self) -> bool: ...

    def stop(self) -> None: ...


class PynputHotkeySource:
    """Production hotkey source using pynput's global hotkey listener."""

    def __init__(self, hotkey_spec: str):
        self._hotkey_spec = hotkey_spec
        self._flag = threading.Event()
        self._listener = None

    def start(self) -> None:
        from pynput import keyboard

        self._flag.clear()
        self._listener = keyboard.GlobalHotKeys({self._hotkey_spec: self._flag.set})
        self._listener.start()

    def pressed(self) -> bool:
        if self._flag.is_set():
            self._flag.clear()
            return True
        return False

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None


class PanicHotkeyGuard:
    """Guard: fires "panic hotkey" the first time the configured combo is
    pressed after :meth:`start`."""

    name = "panic_hotkey"

    def __init__(self, cfg: Config, source_factory: Callable[[str], HotkeySource] | None = None):
        self._hotkey_spec = cfg.get("guards", "panic_hotkey")
        self._source_factory = source_factory or PynputHotkeySource
        self._source: HotkeySource | None = None

    def start(self) -> None:
        self._source = self._source_factory(self._hotkey_spec)
        self._source.start()

    def poll(self) -> str | None:
        if self._source is not None and self._source.pressed():
            return "panic hotkey"
        return None

    def stop(self) -> None:
        if self._source is not None:
            self._source.stop()
            self._source = None
