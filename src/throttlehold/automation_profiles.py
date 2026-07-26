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
    # Left-stick deflection held for the whole run. Only the CR profile uses
    # it, to lean the car into the barrier it is parked against.
    steer: float = 0.0
    # Stage 1 -- no input at all, letting the car settle after the event
    # drops it in. Counts inside ``run_duration_s`` rather than on top of
    # it, so the timed window is still driven end to end.
    settle_duration_s: float = 0.0
    # Stage 2 -- throttle only, rolling the car forward. Used as the
    # fixed-duration fallback when ``approach_throttle`` is unset or motion
    # sensing is unavailable.
    roll_duration_s: float = 0.0
    # Stage 2, closed-loop form. When non-zero, the roll is driven at this
    # throttle until the car is observed to stop against the obstacle
    # rather than for a fixed number of seconds. Deliberately part
    # throttle: the car has to *touch* the obstacle, not climb it.
    approach_throttle: float = 0.0
    prerequisite: str = ""


PROFILES: dict[FarmMode, AutomationProfile] = {
    FarmMode.CR: AutomationProfile(
        mode=FarmMode.CR,
        label="CR — 150,000",
        share_code="321498516",
        run_duration_s=30.0,
        # The glitch, as it actually works: roll forward until the front
        # tyre *touches* the stone the car is parked in front of, then hold
        # full throttle against the handbrake. That scores 1,300 skill
        # points, and leaving the event banks 75,000 CR.
        #
        # Both halves matter and only the first was ever unreliable. The
        # hold below is the canonical one. What used to break was the
        # approach: a fixed roll duration cannot land on the stone, because
        # the event drops the car in at a slightly different attitude every
        # attempt. Too short and the car never reaches the stone; too long
        # and it climbs over it and burns out on open road, which banks the
        # opening 100 points and nothing more. Measured live, a fixed roll
        # produced 0-1,575 points across attempts.
        #
        # ``approach_throttle`` replaces that with a closed loop: creep at
        # part throttle and watch the rendered frame until the car stops
        # moving, which is the stone stopping it. Part throttle also keeps
        # the approach slow enough that touching the stone cannot turn into
        # climbing it.
        throttle=1.0,
        handbrake=True,
        settle_duration_s=0.8,
        approach_throttle=0.25,
        # Fallback only, used when motion sensing is unavailable so the
        # profile still behaves the way it did before the closed loop.
        roll_duration_s=0.4,
        prerequisite=(
            "1. Use Horizon Solo/offline and keep Forza visible in borderless-windowed mode.\n"
            "2. Set your desired difficulty/assists before starting; the app does not change them.\n"
            "3. Just stay in free roam -- do not open the pause menu yourself. "
            "Clicking START moves focus off Forza, which pauses the game and "
            "leaves the World Map tile selected, which is the state START "
            "expects.\n"
            "4. The app takes focus back to Forza itself before typing the share "
            "code, and refuses to type at all if it cannot.\n"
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
