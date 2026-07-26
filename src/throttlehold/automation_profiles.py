"""Built-in farming profiles derived from the referenced FH6 walkthrough."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class FarmMode(str, Enum):
    CR = "cr"
    SP = "sp"
    XP = "xp"


@dataclass(frozen=True)
class AutomationProfile:
    mode: FarmMode
    label: str
    share_code: str | None
    run_duration_s: float
    throttle: float = 1.0
    handbrake: bool = False
    # The CR challenge opens with an obstacle just ahead, and getting onto
    # it takes three stages. Both durations below are only meaningful when
    # ``handbrake`` is set, and both count inside ``run_duration_s`` rather
    # than on top of it, so the timed window is still driven end to end.
    #
    # Stage 1 -- no input at all, letting the car settle after the event
    # drops it in. Driving before it is steady is what threw the approach
    # off.
    settle_duration_s: float = 0.0
    # Stage 2 -- throttle only, to roll forward onto the obstacle. Raise it
    # if the car stops short, lower it if it overshoots.
    roll_duration_s: float = 0.0
    # Stage 3 is the rest of the window: throttle plus handbrake, holding
    # the car on the obstacle.
    prerequisite: str = ""


PROFILES: dict[FarmMode, AutomationProfile] = {
    FarmMode.CR: AutomationProfile(
        mode=FarmMode.CR,
        label="CR — 150,000",
        share_code="321498516",
        run_duration_s=30.0,
        # Burnout throttle, applied once the handbrake engages. Spelled out
        # rather than left to the dataclass default so both throttle levels
        # are visible together.
        throttle=1.0,
        handbrake=True,
        settle_duration_s=0.8,
        roll_duration_s=0.4,
        prerequisite=(
            "1. Use Horizon Solo/offline and keep Forza visible in borderless-windowed mode.\n"
            "2. Set your desired difficulty/assists before starting; the app does not change them.\n"
            "3. From free roam, open the pause menu and leave the World Map tile selected.\n"
            "4. Keep Forza focused: the share code is typed on the keyboard and "
            "is refused if another window has focus.\n"
            "5. Do not enter the blueprint yourself. START searches for share code "
            "321 498 516, holds RT + A for the full 30-second window, then exits "
            "the event -- the payout is only credited on exit -- and re-enters."
        ),
    ),
    FarmMode.SP: AutomationProfile(
        mode=FarmMode.SP,
        label="SP — 9–10 skill points",
        share_code="122697651",
        run_duration_s=23.0,
        prerequisite="Fully upgraded Subaru Impreza 22B STI; pause menu open on World Map.",
    ),
    FarmMode.XP: AutomationProfile(
        mode=FarmMode.XP,
        label="XP — 1,044",
        share_code=None,
        run_duration_s=40.0,
        prerequisite="XP-perk car parked at the chosen Time Attack entrance; pause menu open.",
    ),
}
