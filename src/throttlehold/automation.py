"""OCR-guided farming loop using the existing virtual-Xbox backend."""

from __future__ import annotations

import atexit
import ctypes
import queue
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable, Protocol

from throttlehold.automation_profiles import AutomationProfile
from throttlehold.backends.base import ControllerState, GamepadButton, ThrottleBackend
from throttlehold.config import Config
from throttlehold.screen import (
    ScreenObservation,
    ScreenRecognizer,
    focus_game_window,
    is_game_foreground,
)


class AutomationStage(str, Enum):
    IDLE = "idle"
    NAVIGATING = "navigating"
    LOADING = "loading"
    FARMING = "farming"
    RESULTS = "results"
    # The cycle leaves the event here rather than restarting in place: the
    # challenge payout is only credited on exit.
    BANKING = "banking"
    ERROR = "error"


class AutomationStopped(RuntimeError):
    """Internal signal for an intentional, clean automation stop."""


@dataclass(frozen=True)
class AutomationStatus:
    stage: AutomationStage
    profile: str | None
    elapsed_s: float
    cycle_count: int
    detected_text: str
    ocr_confidence: float
    stop_reason: str | None
    last_error: str | None


class GuardLike(Protocol):
    name: str

    def start(self) -> None: ...
    def poll(self) -> str | None: ...
    def stop(self) -> None: ...


class MotionSensorLike(Protocol):
    """See :mod:`throttlehold.motion`. ``sample`` may return ``None``."""

    def probe(self) -> tuple[bool, str]: ...
    def reset(self) -> None: ...
    def sample(self) -> object | None: ...


class NumericTextInjector:
    """Type only digits and Enter through Win32 SendInput."""

    _VK_RETURN = 0x0D

    _VK_BACK = 0x08

    def type_share_code(
        self, digits: str, key_delay_s: float = 0.08, clear_presses: int = 20
    ) -> None:
        if not digits.isdigit():
            raise ValueError("share code must contain digits only")
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        # The field can retain an earlier partial search. Forza's text box
        # does not honor Ctrl+A reliably, so clear it with bounded Backspaces.
        for _ in range(clear_presses):
            user32.keybd_event(self._VK_BACK, 0, 0, 0)
            time.sleep(key_delay_s / 2)
            user32.keybd_event(self._VK_BACK, 0, 2, 0)
            time.sleep(key_delay_s / 2)
        for char in digits:
            vk = ord(char)
            user32.keybd_event(vk, 0, 0, 0)
            time.sleep(key_delay_s)
            user32.keybd_event(vk, 0, 2, 0)
            time.sleep(key_delay_s)
        user32.keybd_event(self._VK_RETURN, 0, 0, 0)
        time.sleep(key_delay_s)
        user32.keybd_event(self._VK_RETURN, 0, 2, 0)


class AutomationEngine:
    """Single-owner-thread automation state machine.

    Navigation is conservative: every action is followed by OCR validation,
    and any timeout releases the complete controller state before entering
    ERROR. The sequences target the standard FH6 Xbox layout.
    """

    # Require the documented Campaign/World Map start screen. Generic tab
    # labels are always visible and cannot prove which tab is selected.
    _MENU_TOKENS = ("世界地圖", "WORLD MAP")
    _CREATIVE_HUB_TOKENS = ("創意中心", "CREATIVE HUB")
    _EVENTLAB_HOME_TOKENS = ("進行賽事", "PERFORM EVENT", "遊玩挑戰", "PLAY CHALLENGES")
    _CHALLENGE_BROWSER_TOKENS = ("挑戰", "CHALLENGES", "熱門", "POPULAR")
    _SEARCH_TOKENS = ("搜尋", "SEARCH", "分享代碼", "SHARE CODE")
    _CODE_ENTRY_TOKENS = ("輸入分享代碼", "ENTER SHARE CODE")
    _SEARCH_RESULTS_TOKENS = ("搜尋結果", "SEARCH RESULTS")
    _RACE_TOKENS = (
        "剩餘時間",
        "TIME REMAINING",
        "目標",
        "TARGET",
        "TIME ATTACK",
        # This title stays visible throughout the verified CR challenge and
        # survives OCR reliably even when Traditional Chinese text does not.
        "BIGGEST MONEY GLITCH",
        "150K IN 30 SECONDS",
    )
    _ACTIVE_RACE_TOKENS = ("剩餘時間", "TIME REMAINING", "目標", "TARGET")
    _RESULT_TOKENS = ("挑戰完成", "CHALLENGE COMPLETE", "結果", "RESULTS", "繼續", "CONTINUE")
    # A failed attempt (the car never mounts the opening obstacle) also
    # paints "繼續"/CONTINUE, so _RESULT_TOKENS alone cannot tell success
    # from failure -- the exit path then ran against the wrong screen while
    # believing the event had been left and banked. These are checked
    # first, and they must never overlap _RESULT_TOKENS.
    #
    # "挑戰失敗" is the confirmed on-screen string. Deliberately narrow:
    # a token that also appears on the *success* results screen would stop
    # a good run as failed, which is worse than missing a failure. Retry
    # button labels are the obvious trap -- a results screen offers Retry
    # whether the attempt passed or not -- so they are not listed here.
    _FAILURE_TOKENS = ("挑戰失敗", "CHALLENGE FAILED", "失敗", "FAILED")
    # Exit-to-bank sequence. The challenge payout is only credited when the
    # event is left -- restarting in place with B loops forever and banks
    # nothing, which is why cycle counts rose while the balance did not.
    #
    # Tokens here are matched as substrings of the whole normalized frame,
    # so short generic ones are false-positive magnets: bare "RATE" is a
    # substring of ACCELERATE, and bare "取消" (Cancel) sits on nearly
    # every dialog in the game. Both let an unrelated screen satisfy this
    # gate. Keep every token specific to the rating prompt itself.
    _RATING_TOKENS = ("是否要為挑戰評分", "評分", "RATE THIS", "喜歡")
    # Presses buffered into the loading screen toggle the pause menu the
    # instant free roam goes live, which can leave it shut on an even
    # count. Gate MENU presses on this clearing first.
    _LOADING_TOKENS = ("載入中", "LOADING")
    # Genuinely unrecoverable: no amount of button pressing gets past these,
    # so they abort the run.
    _BLOCKING_TOKENS = (
        "此功能尚未解鎖",
        "FEATURE NOT UNLOCKED",
    )
    # Recoverable, and self-inflicted. Stopping automation unplugs the
    # virtual pad, which makes Forza raise its controller-disconnected
    # dialog; the pad is plugged straight back in when automation next
    # starts, so by the time this is read the controller is present and the
    # dialog just needs dismissing. Treating it as blocking meant every
    # START after a STOP failed instantly on a dialog the app itself had
    # caused.
    _CONTROLLER_DIALOG_TOKENS = (
        "控制器已斷線",
        "CONTROLLER DISCONNECTED",
        "請重新連接控制器",
        "RECONNECT YOUR CONTROLLER",
    )

    def __init__(
        self,
        backend: ThrottleBackend,
        guards: Iterable[GuardLike],
        recognizer: ScreenRecognizer,
        cfg: Config,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        injector: NumericTextInjector | None = None,
        register_atexit: bool = True,
        motion: "MotionSensorLike | None" = None,
    ):
        # Optional on purpose: without it the staged start falls back to the
        # profile's fixed roll duration, which is worse but still runs. A
        # missing numpy/PIL must not stop the app farming.
        self._motion = motion
        self._backend = backend
        self._guards = list(guards)
        self._recognizer = recognizer
        self._cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self._injector = injector or NumericTextInjector()
        self._lock = threading.RLock()
        self._commands: queue.Queue[tuple[str, object | None]] = queue.Queue()
        self._stage = AutomationStage.IDLE
        self._profile: AutomationProfile | None = None
        self._started_at: float | None = None
        self._cycle_count = 0
        self._last_observation = ScreenObservation("", 0.0)
        self._stop_reason: str | None = None
        self._last_error: str | None = None
        self._stop_requested = threading.Event()
        if register_atexit:
            atexit.register(self.release_now)

    def submit_start(self, profile: AutomationProfile) -> None:
        self._stop_requested.clear()
        self._commands.put(("start", profile))

    def submit_stop(self, reason: str = "user") -> None:
        self._stop_reason = reason
        self._stop_requested.set()
        self._commands.put(("stop", reason))

    @property
    def stage(self) -> AutomationStage:
        with self._lock:
            return self._stage

    def status(self) -> AutomationStatus:
        with self._lock:
            elapsed = 0.0 if self._started_at is None else self._clock() - self._started_at
            return AutomationStatus(
                self._stage,
                None if self._profile is None else self._profile.mode.value,
                elapsed,
                self._cycle_count,
                self._last_observation.text[:240],
                self._last_observation.confidence,
                self._stop_reason,
                self._last_error,
            )

    def run(self, stop_event: threading.Event) -> None:
        try:
            while not stop_event.is_set():
                self.tick()
                self._sleep(float(self._cfg.get("automation", "poll_interval_s")))
        finally:
            self.release_now()

    def tick(self) -> AutomationStatus:
        self._drain_commands()
        if self._stage in (AutomationStage.IDLE, AutomationStage.ERROR):
            return self.status()
        reason = self._poll_guards()
        if reason:
            self._stop(reason)
        return self.status()

    def _drain_commands(self) -> None:
        while True:
            try:
                kind, payload = self._commands.get_nowait()
            except queue.Empty:
                return
            if kind == "stop":
                self._stop(str(payload or "user"))
            elif kind == "start" and self._stage in (AutomationStage.IDLE, AutomationStage.ERROR):
                self._start(payload)  # type: ignore[arg-type]

    def _start(self, profile: AutomationProfile) -> None:
        if not getattr(self._backend, "supports_automation", False):
            self._fail("selected backend does not support automation")
            return
        ok, reason = self._recognizer.probe()
        if not ok:
            self._fail(reason)
            return
        try:
            self._backend.open()
            for guard in self._guards:
                hook = getattr(guard, "on_backend_opened", None)
                if hook:
                    hook(self._backend)
                guard.start()
            self._profile = profile
            self._cycle_count = 0
            self._started_at = self._clock()
            self._stop_reason = None
            self._last_error = None
            self._navigate_and_loop()
        except AutomationStopped as exc:
            self._stop(str(exc))
        except Exception as exc:
            self._fail(str(exc))

    def _navigate_and_loop(self) -> None:
        self._navigate_to_event()
        while not self._stop_requested.is_set():
            self._run_cycle()

    def _navigate_to_event(self) -> None:
        """Menu navigation up to a loaded blueprint. Split from the cycle loop
        so development probes can reach the event without farming it."""
        assert self._profile is not None
        self._stage = AutomationStage.NAVIGATING
        self._wait_for(self._MENU_TOKENS, "pause menu")
        if self._profile.share_code:
            # The prerequisite and OCR check above guarantee Campaign/World
            # Map, so Creative Hub is exactly four tabs to the right.
            for _ in range(4):
                self._pulse(GamepadButton.RIGHT_SHOULDER)
            self._pulse(GamepadButton.A)
            self._wait_for(self._EVENTLAB_HOME_TOKENS, "EventLab home")
            self._pulse(GamepadButton.DPAD_DOWN)
            self._pulse(GamepadButton.A)
            self._wait_for(self._CHALLENGE_BROWSER_TOKENS, "Play Challenges browser")
            self._pulse(GamepadButton.VIEW)
            self._wait_for(self._SEARCH_TOKENS, "challenge search")
            self._pulse(GamepadButton.DPAD_UP)
            self._pulse(GamepadButton.A)
            self._wait_for(self._CODE_ENTRY_TOKENS, "share-code entry")
            for guard in self._guards:
                suppress = getattr(guard, "suppress_for", None)
                if suppress:
                    suppress(4.0)
            # keybd_event is delivered to the focused window, not to the game.
            # Refuse rather than type the share code, its clearing backspaces
            # and Enter into whatever the user happens to be doing. Do not
            # steal focus to work around this.
            self._await_game_focus()
            self._injector.type_share_code(
                self._profile.share_code,
                float(self._cfg.get("automation", "typing_key_delay_s")),
                int(self._cfg.get("automation", "share_code_clear_presses")),
            )
            # The trailing Enter in type_share_code closes the code dialog, so
            # there is nothing to verify: with no retry path, an OCR check here
            # could only turn a working run into a timeout. Just let the dialog
            # finish fading so the Down press below is not swallowed by that
            # transition.
            self._sleep(float(self._cfg.get("automation", "loading_fallback_s")))
            self._pulse(GamepadButton.DPAD_DOWN)
            self._pulse(GamepadButton.A)
            self._wait_for(self._SEARCH_RESULTS_TOKENS, "challenge search results")
            self._pulse(GamepadButton.A)
        else:
            # XP prerequisite: paused while parked at a Time Attack entrance.
            self._pulse(GamepadButton.B)
            self._pulse(GamepadButton.X)
            self._pulse(GamepadButton.A)
        self._stage = AutomationStage.LOADING
        # Only prove the blueprint loaded here. The challenge title is
        # painted on the intro card long before the timed window opens, so
        # the live countdown is gated inside the cycle instead.
        self._wait_for(self._RACE_TOKENS, "event start", timeout=self._event_timeout())

    def _await_game_focus(self) -> None:
        """Raise the game and confirm it holds focus before any typing.

        The share code is typed with ``keybd_event``, which Windows delivers to
        the focused window rather than to a chosen process. Focus is therefore
        taken deliberately and then *verified*; a failed activation must abort
        instead of typing the code, its clearing backspaces and Enter into
        whatever the user has in front of them.
        """
        title = str(self._cfg.get("guards", "window_title_substring"))
        deadline = self._clock() + self._event_timeout()
        while self._clock() < deadline:
            reason = self._poll_guards()
            if reason:
                raise AutomationStopped(reason)
            if is_game_foreground(title) or focus_game_window(title):
                # Activation is asynchronous; let the window settle so the
                # first keystrokes are not delivered to the outgoing window.
                self._sleep(float(self._cfg.get("automation", "menu_settle_s")))
                if is_game_foreground(title):
                    return
            self._sleep(float(self._cfg.get("automation", "ocr_poll_interval_s")))
        raise TimeoutError(
            f"could not give {title} keyboard focus; refused to type the share "
            "code into another window"
        )

    def _event_timeout(self) -> float:
        return float(self._cfg.get("automation", "event_start_timeout_s"))

    def _free_roam_return_timeout(self) -> float:
        return float(self._cfg.get("automation", "free_roam_return_timeout_s"))

    def _run_cycle(self) -> None:
        assert self._profile is not None
        self._stage = AutomationStage.FARMING
        buttons = frozenset({GamepadButton.A}) if self._profile.handbrake else frozenset()
        state = ControllerState(
            self._profile.throttle, buttons, steer=self._profile.steer
        )
        # Staged start, in order:
        #   1. no input, so the car settles after the event drops it in
        #   2. throttle only, for profiles that must travel before scoring
        #   3. the profile's full hold state for the rest of the window
        # Driving before the car is steady is what threw the CR approach
        # off, so stage 1 is never skipped for a profile that asks for it.
        #
        # This is gated on the stage durations alone. It used to also
        # require ``handbrake``, which silently disabled the settle stage
        # the moment the CR profile stopped using the handbrake -- exactly
        # the profile the staging exists for.
        staged = (
            self._profile.settle_duration_s > 0.0
            or self._profile.roll_duration_s > 0.0
        )
        settle_state = ControllerState()
        roll_state = ControllerState(
            self._profile.approach_throttle or self._profile.throttle, frozenset()
        )
        # The intro is part of stage 1: holding throttle through it would
        # mean the car is still moving when the timed window opens.
        intro_state = settle_state if staged else state
        self._backend.apply_state(intro_state)
        # The intro/countdown-in plays for a variable 10-20s after the
        # blueprint loads. Anchoring run_duration_s to cycle start spent
        # most of the timed window on that intro and left the car coasting
        # for the remainder, which collapses the skill chain and the payout.
        # Hold throttle through the intro, then start the clock on the live
        # countdown so the full challenge is driven.
        self._hold_until_active(intro_state)
        deadline = self._clock() + self._profile.run_duration_s
        # Both stage boundaries are carved out of run_duration_s rather
        # than added to it, so the timed window is still driven end to end.
        settle_until = self._clock() + self._profile.settle_duration_s
        roll_until = settle_until + self._profile.roll_duration_s
        # Closed-loop approach: roll until the frame stops changing (the
        # obstacle stopping the car) instead of for a fixed duration. Falls
        # back to roll_until when the profile does not ask for it or the
        # sensor is unavailable.
        closed_loop = self._motion is not None and self._profile.approach_throttle > 0.0
        if closed_loop:
            self._motion.reset()  # type: ignore[union-attr]
            roll_until = settle_until + float(
                self._cfg.get("automation", "approach_timeout_s")
            )
        floor_samples: list[float] = []
        thresholds: tuple[float, float] | None = None
        moved = False
        still_run = 0
        contact = False
        while self._clock() < deadline:
            reason = self._poll_guards()
            if reason:
                self._stop(reason)
                return
            now = self._clock()
            if now < settle_until:
                self._backend.apply_state(settle_state)
                if closed_loop:
                    # The car is known stationary here, so this is the only
                    # part of the attempt that can calibrate the noise floor.
                    ground = self._sample_ground()
                    if ground is not None:
                        floor_samples.append(ground)
            elif not contact and now < roll_until:
                self._backend.apply_state(roll_state)
                if closed_loop:
                    if thresholds is None:
                        thresholds = self._motion_thresholds(floor_samples)
                    ground = self._sample_ground()
                    if ground is not None:
                        still_th, move_th = thresholds
                        if not moved:
                            # Require the car to be seen moving before any
                            # stillness counts, or the stationary frames at
                            # the very start of the roll read as contact.
                            moved = ground > move_th
                        elif ground < still_th:
                            still_run += 1
                            contact = still_run >= int(
                                self._cfg.get("automation", "motion_contact_samples")
                            )
                        else:
                            still_run = 0
            else:
                self._backend.apply_state(state)
            self._sleep(float(self._cfg.get("automation", "poll_interval_s")))
        self._backend.apply_state(ControllerState())
        self._stage = AutomationStage.RESULTS
        # Traditional-Chinese result text is occasionally missed entirely by
        # RapidOCR. The hold duration already spans the full timed challenge,
        # so a bounded settle fallback is safe here. Failure tokens are
        # accepted here too: a failed attempt paints its own screen, and the
        # gate has to *see* it rather than sit until the fallback fires.
        self._wait_for(
            self._RESULT_TOKENS + self._FAILURE_TOKENS,
            "results",
            allow_timeout_fallback=True,
        )
        if self._stop_requested.is_set():
            self._stop(self._stop_reason or "user")
            return
        if self._last_observation.contains_any(self._FAILURE_TOKENS):
            # The attempt failed, so there is nothing to bank and the
            # completion outro the exit path expects was never painted.
            # Running that path anyway is what made the app believe it had
            # left and banked an event it never finished.
            self._retry_failed_event()
            # Deliberately no _cycle_count bump and no _exit_event: the
            # next cycle drives the retried attempt from the top.
            return
        self._stage = AutomationStage.BANKING
        # Throttle stays released for the whole exit path on purpose: the
        # profile's hold set can include A, which would confirm dialogs.
        self._exit_event()
        # Counted only once the event has actually been left. The payout is
        # credited on exit, so a count bumped before _exit_event() reports
        # cycles that earned nothing -- and anything watching the count to
        # decide when it is safe to stop will cut the exit off part-way and
        # forfeit the very payout it was waiting for.
        self._cycle_count += 1
        self._navigate_to_event()

    def _sample_ground(self) -> float | None:
        """One motion reading, or ``None`` if there isn't a usable one.

        A capture that fails mid-attempt must not end the attempt: the
        fallback is simply that the roll runs to its timeout, which is the
        behaviour the fixed-duration version had anyway.
        """

        if self._motion is None:
            return None
        try:
            sample = self._motion.sample()
        except Exception as exc:
            self._last_error = f"motion sensing failed: {exc}"
            return None
        return None if sample is None else float(getattr(sample, "ground"))

    def _motion_thresholds(self, floor_samples: list[float]) -> tuple[float, float]:
        """Derive (still, moving) thresholds from the settle-stage samples.

        The *quietest* sample is used rather than the mean or the maximum:
        the settle window routinely catches the tail of the intro camera
        move, and any statistic that includes it reads far above the real
        noise floor. The absolute minimums below then stop a completely
        polluted window from producing thresholds so slack that a
        decelerating car counts as stopped.
        """

        floor = min(floor_samples) if floor_samples else 0.0
        still = max(
            floor * float(self._cfg.get("automation", "motion_still_ratio")),
            float(self._cfg.get("automation", "motion_still_floor")),
        )
        move = max(
            floor * float(self._cfg.get("automation", "motion_move_ratio")),
            float(self._cfg.get("automation", "motion_move_floor")),
        )
        return still, move

    def _retry_failed_event(self) -> None:
        """Accept the failure screen's 再試一次 prompt and run the attempt again.

        A failed attempt banks nothing, so unlike a completed one there is no
        payout to protect by leaving the event -- retrying in place is both
        correct here and far cheaper than the full exit-and-renavigate path.

        The retry is verified by the prompt *disappearing*, not by the race
        tokens reappearing: the failure screen still paints the challenge
        title ("BIGGEST MONEY GLITCH"), so it satisfies _RACE_TOKENS on its
        own and that gate would pass instantly without anything happening.
        The live countdown is then gated by the next cycle's
        _hold_until_active, which waits on _ACTIVE_RACE_TOKENS.
        """
        self._pulse(GamepadButton.A)
        self._wait_until_absent(
            self._FAILURE_TOKENS,
            "challenge failed prompt",
            timeout=self._event_timeout(),
        )

    def _exit_event(self) -> None:
        """Leave the event so the challenge payout is actually credited.

        A on the completion outro leaves the event outright -- it goes straight
        to the challenge rating dialog. B would instead retry the challenge,
        which restarts in place and banks nothing.
        """
        self._pulse(GamepadButton.A)
        self._wait_for(
            self._RATING_TOKENS,
            "challenge rating dialog",
            timeout=self._event_timeout(),
        )
        # Decline the rating rather than casting one on the player's account.
        self._pulse(GamepadButton.DPAD_DOWN)
        self._pulse(GamepadButton.DPAD_DOWN)
        self._pulse(GamepadButton.A)
        self._pulse(GamepadButton.B)
        self._pulse(GamepadButton.B)
        # Leaving an EventLab challenge unloads the event and streams the
        # open world back in -- far longer than the in-event gates above,
        # and this single deadline covers both waits below (see
        # free_roam_return_timeout_s in config.toml).
        return_deadline = self._clock() + self._free_roam_return_timeout()
        # Wait for the loading screen to clear before pressing MENU at all
        # as the common case: a MENU press buffered during the load toggles
        # the pause menu the instant free roam goes live, which can leave it
        # shut. This is a single-instant sample, though -- OCR can catch an
        # interim non-loading frame (e.g. the reward summary) before the
        # loading screen actually paints, so _LOADING_TOKENS is also passed
        # to _pulse_until_seen below as withhold_tokens: it withholds MENU
        # on its own read of the loading screen, closing that race rather
        # than relying solely on this gate. A missed/absent loading screen
        # must not deadlock the cycle, so this falls through on timeout
        # instead of raising.
        self._wait_until_absent(
            self._LOADING_TOKENS,
            "loading screen",
            timeout=max(0.0, return_deadline - self._clock()),
            allow_timeout_fallback=True,
        )
        self._pulse_until_seen(
            GamepadButton.MENU,
            self._MENU_TOKENS,
            max(0.0, return_deadline - self._clock()),
            "free-roam pause menu",
            withhold_tokens=self._LOADING_TOKENS,
        )

    def _hold_until_active(self, state: ControllerState) -> None:
        """Keep the throttle applied until the challenge countdown is live.

        Unlike :meth:`_wait_for` this never drops controller output while it
        polls -- releasing between the intro and the countdown is what let
        the car coast into the timed window with no chain built up.
        """
        minimum = float(self._cfg.get("automation", "ocr_min_confidence"))
        deadline = self._clock() + self._event_timeout()
        # Do-while: the deadline is checked after one observe/act pass, not
        # before, so a zero-or-negative remaining budget still yields one
        # real attempt instead of raising with zero observations.
        while True:
            reason = self._poll_guards()
            if reason:
                raise AutomationStopped(reason)
            self._backend.apply_state(state)
            self._last_observation = self._recognizer.observe()
            self._handle_blocking_dialogs()
            if (
                self._last_observation.confidence >= minimum
                and self._last_observation.contains_any(self._ACTIVE_RACE_TOKENS)
            ):
                return
            if self._clock() >= deadline:
                break
            self._sleep(float(self._cfg.get("automation", "ocr_poll_interval_s")))
        raise TimeoutError("OCR timeout waiting for live challenge countdown")

    def _pulse_until_seen(
        self,
        button: GamepadButton,
        tokens: tuple[str, ...],
        timeout: float,
        label: str,
        withhold_tokens: tuple[str, ...] = (),
    ) -> None:
        """Re-observe on a deadline, pressing ``button`` between checks.

        Do-while: the deadline is checked after one observe/act pass, not
        before, so a zero-or-negative remaining budget (e.g. a shared
        deadline already spent by an earlier gate) still yields one real
        attempt instead of raising with zero observations. Unlike a
        press-count budget, this also survives a late-arriving screen: a
        slow load just means more (guard-checked, spaced-out) presses
        before the deadline, not an early false timeout.

        When ``withhold_tokens`` is given and the current observation reads
        those tokens (e.g. the loading screen), the press for that pass is
        skipped -- observation continues instead -- so a loading screen
        that appears a beat after an upstream absence-gate sampled a clear
        frame still never gets a press buffered into it.
        """
        minimum = float(self._cfg.get("automation", "ocr_min_confidence"))
        deadline = self._clock() + timeout
        while True:
            reason = self._poll_guards()
            if reason:
                raise AutomationStopped(reason)
            self._last_observation = self._recognizer.observe()
            self._handle_blocking_dialogs()
            if (
                self._last_observation.confidence >= minimum
                and self._last_observation.contains_any(tokens)
            ):
                return
            withheld = bool(withhold_tokens) and self._last_observation.contains_any(
                withhold_tokens
            )
            if not withheld:
                # _pulse()'s own settle sleep spaces presses out; nothing
                # extra is needed here to avoid spamming the button every
                # OCR poll.
                self._pulse(button)
            if self._clock() >= deadline:
                break
            if withheld:
                self._sleep(float(self._cfg.get("automation", "ocr_poll_interval_s")))
        raise TimeoutError(f"OCR could not reach {label}")

    def _wait_for(
        self,
        tokens: tuple[str, ...],
        label: str,
        allow_timeout_fallback: bool = False,
        timeout: float | None = None,
    ) -> None:
        if timeout is None:
            timeout = float(self._cfg.get("automation", "stage_timeout_s"))
        minimum = float(self._cfg.get("automation", "ocr_min_confidence"))
        deadline = self._clock() + timeout
        # Do-while: the deadline is checked after one observe/act pass, not
        # before, so a zero-or-negative remaining budget still yields one
        # real attempt instead of raising with zero observations.
        while True:
            reason = self._poll_guards()
            if reason:
                raise AutomationStopped(reason)
            self._last_observation = self._recognizer.observe()
            self._handle_blocking_dialogs()
            if self._last_observation.confidence >= minimum and self._last_observation.contains_any(tokens):
                return
            if self._clock() >= deadline:
                break
            self._sleep(float(self._cfg.get("automation", "ocr_poll_interval_s")))
        if allow_timeout_fallback:
            self._sleep(float(self._cfg.get("automation", "loading_fallback_s")))
            return
        raise TimeoutError(f"OCR timeout waiting for {label}")

    def _wait_until_absent(
        self,
        tokens: tuple[str, ...],
        label: str,
        timeout: float | None = None,
        allow_timeout_fallback: bool = False,
    ) -> None:
        if timeout is None:
            timeout = float(self._cfg.get("automation", "stage_timeout_s"))
        deadline = self._clock() + timeout
        # Do-while: the deadline is checked after one observe/act pass, not
        # before, so a zero-or-negative remaining budget still yields one
        # real attempt instead of raising with zero observations.
        while True:
            reason = self._poll_guards()
            if reason:
                raise AutomationStopped(reason)
            self._last_observation = self._recognizer.observe()
            self._handle_blocking_dialogs()
            if not self._last_observation.contains_any(tokens):
                return
            if self._clock() >= deadline:
                break
            self._sleep(float(self._cfg.get("automation", "ocr_poll_interval_s")))
        if allow_timeout_fallback:
            # A screen that is never detected as present (already gone, or
            # OCR misses the token outright) must not deadlock the caller.
            self._sleep(float(self._cfg.get("automation", "loading_fallback_s")))
            return
        raise TimeoutError(f"OCR timeout waiting for {label} to close")

    def _handle_blocking_dialogs(self) -> None:
        """Abort on a hard block; dismiss the controller dialog and carry on.

        Called from every observe loop. The two cases are deliberately not
        treated alike: a locked feature is terminal, whereas the
        controller-disconnected dialog is transient and usually self-
        inflicted (see _CONTROLLER_DIALOG_TOKENS). Dismissing it costs one
        button press; failing on it costs the whole run.
        """

        if self._last_observation.contains_any(self._BLOCKING_TOKENS):
            raise RuntimeError(
                f"Forza blocked automation: {self._last_observation.text[:160]}"
            )
        if self._last_observation.contains_any(self._CONTROLLER_DIALOG_TOKENS):
            self._pulse(GamepadButton.A)

    def _pulse(self, button: GamepadButton) -> None:
        self._backend.apply_state(ControllerState(buttons=frozenset({button})))
        self._sleep(float(self._cfg.get("automation", "button_pulse_s")))
        self._backend.apply_state(ControllerState())
        self._sleep(float(self._cfg.get("automation", "menu_settle_s")))

    def _poll_guards(self) -> str | None:
        if self._stop_requested.is_set():
            return self._stop_reason or "user"
        for guard in self._guards:
            try:
                reason = guard.poll()
            except Exception as exc:
                return f"guard error ({guard.name}): {exc}"
            if reason:
                return reason
        return None

    def _fail(self, error: str) -> None:
        self._last_error = error
        self._stop_reason = "automation error"
        self._safe_release()
        self._stage = AutomationStage.ERROR

    def _stop(self, reason: str) -> None:
        self._stop_reason = reason
        # _navigate_and_loop's owner loop only exits on this flag. A stop
        # that did not set it -- a guard firing, or a failed challenge --
        # left the loop free to spin straight into another cycle against
        # the backend this just closed. submit_start() clears the flag, so
        # setting it here cannot block a later run.
        self._stop_requested.set()
        self._safe_release()
        self._stage = AutomationStage.IDLE
        self._started_at = None

    def _safe_release(self) -> None:
        try:
            self._backend.release()
        except Exception as exc:
            self._last_error = str(exc)
        for guard in self._guards:
            try:
                guard.stop()
            except Exception as exc:
                self._last_error = str(exc)
        try:
            self._backend.close()
        except Exception as exc:
            self._last_error = str(exc)

    def release_now(self) -> None:
        with self._lock:
            self._safe_release()
            self._stage = AutomationStage.IDLE
            self._started_at = None
            if self._stop_reason is None:
                self._stop_reason = "shutdown"
