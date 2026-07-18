"""Guard protocol: the seam between HoldEngine and safety-stop sources.

Structurally identical to ``engine.GuardLike`` (engine.py does not import
this module -- see its docstring for why); this is the canonical
definition guards implement against.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class Guard(Protocol):
    """A safety condition HoldEngine polls once per tick while a hold is
    active (ARMED or HOLDING). ``poll()`` returning a non-``None`` string
    is the human-readable stop reason shown in the GUI and ends the hold.
    """

    name: str

    def start(self) -> None:
        """Called once when a hold begins, before any ``poll()`` call."""
        ...

    def poll(self) -> str | None:
        """Return a stop reason if this guard's condition has fired, else None."""
        ...

    def stop(self) -> None:
        """Called once when a hold ends, regardless of why."""
        ...
