"""Configuration loading, merging, and persistence.

Every timing/threshold used anywhere in the app is sourced from
``config.toml`` (tactical plan section 6: "Anything needs a timing
constant -> it goes in config.toml. No timing literals in source.").

Two layers are merged:

1. The shipped default ``config.toml`` next to the package (or repo root
   in a dev checkout) -- always present, defines every key.
2. A per-user override file at ``%APPDATA%/ThrottleHold/config.toml`` --
   created on first :meth:`Config.save`, holds only the ``[session]``
   values the GUI has changed (throttle level, backend, guard toggles,
   panic hotkey) so those restore across runs.

The user file is merged *over* the shipped defaults section-by-section,
so adding a new key to a future shipped default does not require
touching an existing user file.
"""

from __future__ import annotations

import copy
import os
import sys
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - project targets 3.11+
    import tomli as tomllib  # type: ignore[no-redef]

def default_config_path() -> Path:
    """Locate the shipped default ``config.toml``.

    Two very different layouts have to work:

    * **Source checkout** -- ``src/throttlehold/config.py``, so the repo
      root (and the shipped ``config.toml``) is two parents up.
    * **PyInstaller bundle** -- the interpreter is frozen and the data
      files are unpacked under ``sys._MEIPASS`` (onefile) or sit beside
      the executable (onedir). ``__file__`` points inside the bundle and
      ``parents[2]`` is meaningless there, so it must not be used.

    Getting this wrong is silent in dev and fatal in the built exe (the
    app refuses to start with "config.toml not found"), which is exactly
    the class of bug that only shows up after packaging -- hence the
    explicit frozen branch rather than a clever relative path.
    """

    if getattr(sys, "frozen", False):
        # _MEIPASS exists for onefile; fall back to the exe's own
        # directory for onedir builds, where datas land alongside it.
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        return base / "config.toml"
    return Path(__file__).resolve().parents[2] / "config.toml"


DEFAULT_CONFIG_PATH = default_config_path()

# Bounded retry for the atomic-save rename; see Config._replace_with_retry.
# Short and few on purpose: this runs inside a Qt signal handler, so the
# whole budget has to stay imperceptible during a slider drag.
_SAVE_RETRY_ATTEMPTS = 5
_SAVE_RETRY_INITIAL_DELAY_S = 0.02


def user_config_path() -> Path:
    """Return the per-user override path: %APPDATA%/ThrottleHold/config.toml.

    Falls back to ``~/.throttlehold/config.toml`` if ``APPDATA`` is unset
    (non-Windows dev/test environments).
    """

    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / ".throttlehold"
    return base / "ThrottleHold" / "config.toml" if appdata else base / "config.toml"


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Merge ``overrides`` onto ``base``, recursing into nested sections."""

    merged = copy.deepcopy(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _dump_toml(data: dict[str, Any]) -> str:
    """Minimal TOML writer for the flat/one-level-nested shape config.toml uses.

    Avoids adding a TOML-writer dependency: every section here is a flat
    table of str/int/float/bool values, which is all this file ever needs
    to round-trip.
    """

    lines: list[str] = []
    for section, values in data.items():
        lines.append(f"[{section}]")
        for key, value in values.items():
            lines.append(f"{key} = {_toml_value(value)}")
        lines.append("")
    return "\n".join(lines)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


class Config:
    """Thin wrapper around the merged TOML config with dotted access."""

    def __init__(self, data: dict[str, Any], user_path: Path | None = None):
        self._data = data
        self._user_path = user_path if user_path is not None else user_config_path()

    @classmethod
    def load(cls, path: Path | str | None = None, user_path: Path | str | None = None) -> "Config":
        """Load the shipped defaults and merge the per-user override file over them.

        ``path`` overrides the shipped-defaults location (tests use this
        to point at a fixture). ``user_path`` overrides the per-user
        override location (tests use this to avoid touching the real
        %APPDATA%).
        """

        default_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
        if not default_path.is_file():
            raise FileNotFoundError(
                f"config.toml not found at {default_path}. ThrottleHold ships a default "
                "config.toml; refusing to run without it."
            )
        with default_path.open("rb") as fh:
            data = tomllib.load(fh)

        resolved_user_path = Path(user_path) if user_path is not None else user_config_path()
        if resolved_user_path.is_file():
            try:
                with resolved_user_path.open("rb") as fh:
                    user_data = tomllib.load(fh)
            except (OSError, tomllib.TOMLDecodeError) as exc:
                # A corrupt/partially-written user override file (e.g. a
                # crash mid-write -- save() runs on every slider/checkbox
                # change) must not brick startup. Fall back to the
                # shipped defaults alone rather than propagate.
                warnings.warn(
                    f"ignoring unreadable user config at {resolved_user_path} ({exc}); "
                    "falling back to shipped defaults",
                    stacklevel=2,
                )
            else:
                data = _deep_merge(data, user_data)

        return cls(data, user_path=resolved_user_path)

    def section(self, name: str) -> dict[str, Any]:
        if name not in self._data:
            raise KeyError(f"config.toml is missing required section [{name}]")
        return self._data[name]

    def get(self, section: str, key: str) -> Any:
        sec = self.section(section)
        if key not in sec:
            raise KeyError(f"config.toml [{section}] is missing required key '{key}'")
        return sec[key]

    def set(self, section: str, key: str, value: Any) -> None:
        """Update a value in memory. Call :meth:`save` to persist it.

        Validates the section/key already exist, mirroring :meth:`get`'s
        validation -- every call site in this codebase updates a
        known/shipped key, so a typo'd section or key name (e.g.
        ``cfg.set("sesion", ...)``) fails loudly here exactly as the
        equivalent typo in :meth:`get` would, instead of silently writing
        a dead key into the user's config.toml override.
        """

        sec = self.section(section)
        if key not in sec:
            raise KeyError(f"config.toml [{section}] is missing required key '{key}'")
        sec[key] = value

    def save(self) -> None:
        """Persist the current ``[session]`` values to the per-user override file.

        Only ``[session]`` is written -- the shipped defaults for every
        other section stay authoritative unless a future version changes
        them, and re-shipping an updated default is never shadowed by a
        stale per-user copy of an unrelated section.

        Written atomically (temp file + ``os.replace``) so a crash or
        power loss mid-write can never leave a truncated/corrupt file
        behind -- ``save()`` runs on every slider drag and checkbox
        toggle, so the write window is hit constantly during normal use.
        """

        self._user_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"session": self.section("session")}
        contents = _dump_toml(payload)

        fd, tmp_name = tempfile.mkstemp(
            dir=self._user_path.parent, prefix=f".{self._user_path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(contents)
            self._replace_with_retry(tmp_name)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def _replace_with_retry(self, tmp_name: str) -> None:
        """``os.replace`` onto the user config, tolerating a transient lock.

        On Windows the rename fails with ``PermissionError`` (WinError 5) if
        anything holds the destination open even momentarily -- an
        anti-virus or search indexer reacting to the file this call just
        wrote is enough, and it is timing-dependent rather than reproducible.

        This matters more than a lost write would suggest: ``save()`` is
        called from Qt signal handlers on every slider drag and checkbox
        toggle, so an exception here does not surface as a failed save, it
        escapes into the Qt event loop.

        Retry briefly, then give up with a warning. The file being saved is
        UI state -- which backend was selected, the throttle level -- so
        losing one write is a far better outcome than tearing down the
        window, and the next change writes it again anyway.
        """

        delay = _SAVE_RETRY_INITIAL_DELAY_S
        for attempt in range(_SAVE_RETRY_ATTEMPTS):
            try:
                os.replace(tmp_name, self._user_path)
                return
            except PermissionError:
                if attempt == _SAVE_RETRY_ATTEMPTS - 1:
                    break
                time.sleep(delay)
                delay *= 2
        warnings.warn(
            f"could not persist session settings to {self._user_path} "
            "(the file was locked by another process); the change applies to "
            "this run but was not saved",
            stacklevel=3,
        )
        Path(tmp_name).unlink(missing_ok=True)
