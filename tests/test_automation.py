from __future__ import annotations

import pytest

from throttlehold.automation import (
    AutomationEngine,
    AutomationStage,
    AutomationStopped,
    NumericTextInjector,
)
from throttlehold.automation_profiles import FarmMode, PROFILES
from throttlehold.backends.base import ControllerState, GamepadButton
from throttlehold.backends.fake import FakeBackend
from throttlehold.screen import ScreenObservation, ScriptedRecognizer


def test_builtin_profiles_match_video_share_codes_and_inputs():
    assert PROFILES[FarmMode.CR].share_code == "321498516"
    assert PROFILES[FarmMode.CR].handbrake is True
    assert "Horizon Solo/offline" in PROFILES[FarmMode.CR].prerequisite
    assert "World Map tile selected" in PROFILES[FarmMode.CR].prerequisite
    assert "Do not enter the blueprint yourself" in PROFILES[FarmMode.CR].prerequisite
    assert PROFILES[FarmMode.SP].share_code == "122697651"
    assert PROFILES[FarmMode.SP].run_duration_s == 23.0
    assert PROFILES[FarmMode.XP].share_code is None


def test_screen_observation_normalizes_whitespace_and_case():
    observation = ScreenObservation("Share\n Code  321", 0.9)
    assert observation.contains_any(("share code",))


def test_numeric_injector_rejects_non_digits_before_touching_win32():
    with pytest.raises(ValueError):
        NumericTextInjector().type_share_code("123-456")


def test_fake_backend_applies_and_releases_complete_controller_state():
    backend = FakeBackend()
    backend.open()
    state = ControllerState(1.0, frozenset({GamepadButton.A, GamepadButton.DPAD_UP}))
    backend.apply_state(state)
    assert backend.current_state == state
    backend.release()
    assert backend.current_state == ControllerState()


def test_automation_refuses_nonautomation_backend_and_releases(cfg):
    backend = FakeBackend()
    backend.supports_automation = False
    engine = AutomationEngine(
        backend,
        [],
        ScriptedRecognizer(),
        cfg,
        register_atexit=False,
    )
    engine.submit_start(PROFILES[FarmMode.CR])
    status = engine.tick()
    assert status.stage == AutomationStage.ERROR
    assert "does not support" in status.last_error
    assert backend.current_state == ControllerState()


_COUNTDOWN = ScreenObservation("剩餘時間： 00:29.578 目標： 100技術點數", 0.99)


def test_stop_request_interrupts_farming_and_releases(cfg, clock):
    backend = FakeBackend()
    backend.open()
    engine: AutomationEngine

    def advancing_sleep(seconds: float) -> None:
        clock.advance(seconds)
        if clock.now >= 0.2:
            engine.submit_stop("user")

    engine = AutomationEngine(
        backend,
        [],
        ScriptedRecognizer([_COUNTDOWN]),
        cfg,
        clock=clock,
        sleep=advancing_sleep,
        register_atexit=False,
    )
    engine._profile = PROFILES[FarmMode.CR]
    engine._stage = AutomationStage.FARMING
    engine._started_at = clock()
    engine._run_cycle()

    assert engine.stage == AutomationStage.IDLE
    assert engine.status().stop_reason == "user"
    assert backend.current_state == ControllerState()


def test_share_code_is_never_typed_without_game_focus(cfg, clock, monkeypatch):
    """Regression: keybd_event goes to the focused window, not the game.

    Without this gate the share code, its 20 clearing backspaces and Enter are
    injected into whatever the user is doing in another window.
    """
    import throttlehold.automation as automation

    # Both must be stubbed: leaving focus_game_window live would let the test
    # suite yank the real game window to the foreground.
    monkeypatch.setattr(automation, "is_game_foreground", lambda title: False)
    monkeypatch.setattr(automation, "focus_game_window", lambda title: False)
    engine = AutomationEngine(
        FakeBackend(),
        [],
        ScriptedRecognizer(),
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )
    with pytest.raises(TimeoutError, match="keyboard focus"):
        engine._await_game_focus()


def test_cycle_exits_the_event_so_the_payout_is_credited(cfg, clock):
    """Regression: restarting in place with B banks nothing.

    The challenge payout is only credited on leaving the event, so a cycle
    that loops via restart raises the cycle count forever while the balance
    never moves.
    """
    backend = FakeBackend()
    backend.open()
    calls: list[str] = []
    engine = AutomationEngine(
        backend,
        [],
        ScriptedRecognizer([_COUNTDOWN]),
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )
    engine._profile = PROFILES[FarmMode.CR]
    engine._stage = AutomationStage.FARMING
    engine._started_at = clock()
    engine._exit_event = lambda: calls.append("exit")  # type: ignore[method-assign]
    engine._navigate_to_event = lambda: calls.append("reenter")  # type: ignore[method-assign]
    engine._run_cycle()

    assert calls == ["exit", "reenter"]
    assert engine.status().cycle_count == 1


def test_farming_window_is_anchored_to_countdown_not_cycle_start(cfg, clock):
    """Regression: the intro must not consume the timed challenge window.

    The challenge title is painted on the intro card, so anchoring
    run_duration_s to cycle start drove only the tail of the intro and left
    the car coasting through most of the scored window.
    """
    backend = FakeBackend()
    backend.open()
    intro = ScreenObservation("Biggest Money Glitch 150K in 30 seconds", 0.99)
    # Intro persists for several polls before the countdown appears.
    recognizer = ScriptedRecognizer([intro, intro, intro, _COUNTDOWN])
    throttle_samples: list[float] = []

    def advancing_sleep(seconds: float) -> None:
        clock.advance(seconds)
        throttle_samples.append(backend.current_state.throttle)

    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=advancing_sleep,
        register_atexit=False,
    )
    profile = PROFILES[FarmMode.CR]
    engine._profile = profile
    engine._stage = AutomationStage.FARMING
    engine._started_at = clock()
    # The exit-and-re-enter tail is covered separately; this test is about
    # where the throttle window starts.
    engine._exit_event = lambda: None  # type: ignore[method-assign]
    engine._navigate_to_event = lambda: None  # type: ignore[method-assign]
    engine._hold_until_active(ControllerState(profile.throttle, frozenset()))
    during_intro = list(throttle_samples)
    started = clock()
    engine._run_cycle()

    # Throttle was never dropped while waiting out the intro.
    assert during_intro and all(sample == profile.throttle for sample in during_intro)
    # The full run_duration_s elapsed *after* the countdown was seen.
    assert clock() - started >= profile.run_duration_s
    assert backend.current_state == ControllerState()


def test_pulse_until_seen_uses_a_deadline_not_a_press_count(cfg, clock):
    """Regression: the old budget was press-count based (max_presses=6), which
    at shipped timings expired in ~11-18s wall clock -- far short of the
    20-40s a real free-roam reload takes. A deadline must let it keep
    re-observing/pressing for as long as it is given, not bail after a fixed
    number of attempts.
    """
    backend = FakeBackend()
    backend.open()
    # Never matches any token, so the gate is driven purely by the deadline.
    recognizer = ScriptedRecognizer()
    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )

    with pytest.raises(TimeoutError, match="target screen"):
        engine._pulse_until_seen(GamepadButton.MENU, ("target",), 2.0, "target screen")

    # button_pulse_s + menu_settle_s = 0.12 + 0.45 = 0.57s per press in the
    # test config -- a 2.0s deadline drives well past the old 6-press cap
    # before finally raising.
    assert clock.now >= 2.0


def test_pulse_until_seen_honors_guard_stop_like_other_gates(cfg, clock):
    """Regression: _pulse_until_seen used to ignore guards entirely, so a
    panic-hotkey/window-close during the exit path was not honored until the
    gate finished. It must check _poll_guards() the way _wait_for and
    _hold_until_active do.
    """
    backend = FakeBackend()
    backend.open()
    recognizer = ScriptedRecognizer()
    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )
    engine.submit_stop("panic hotkey")

    with pytest.raises(AutomationStopped, match="panic hotkey"):
        engine._pulse_until_seen(GamepadButton.MENU, ("target",), 10.0, "target screen")


def test_pulse_until_seen_attempts_once_even_with_zero_remaining_budget(cfg, clock):
    """Regression (BLOCKER 1): _exit_event hands _wait_until_absent a timeout
    sized to consume exactly the remaining return_deadline, but on expiry it
    still sleeps loading_fallback_s *on top of* that budget. Back in
    _exit_event, max(0.0, return_deadline - clock()) then clamps to 0.0, so a
    while-condition-checked-first loop never enters its body at all: zero
    observations, zero presses, straight to TimeoutError -- in exactly the
    slow-load scenario the deadline budget exists to survive. The fix must
    guarantee at least one observe/act pass regardless of the remaining
    budget (do-while semantics: check the deadline after the pass, not
    before).
    """
    backend = FakeBackend()
    backend.open()
    recognizer = ScriptedRecognizer()  # never matches any token
    menu_presses: list[bool] = []
    original_apply_state = backend.apply_state

    def spying_apply_state(state: ControllerState) -> None:
        if GamepadButton.MENU in state.buttons:
            menu_presses.append(True)
        original_apply_state(state)

    backend.apply_state = spying_apply_state  # type: ignore[method-assign]
    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )

    with pytest.raises(TimeoutError, match="target screen"):
        engine._pulse_until_seen(GamepadButton.MENU, ("target",), 0.0, "target screen")

    assert menu_presses, "a zero remaining budget must still yield one real attempt"


def test_pulse_until_seen_withholds_menu_press_when_loading_reappears_after_a_false_clear(
    cfg, clock
):
    """Regression (BLOCKER 2): _wait_until_absent only proves the loading
    tokens are absent at the single instant it samples. If OCR catches an
    interim non-loading frame (e.g. the reward summary right after the
    B-presses, before the loading screen paints), the absence-gate returns a
    false "cleared" and _pulse_until_seen used to have no awareness of
    _LOADING_TOKENS itself -- it would press MENU on the very next
    iteration even when that iteration's own read is the loading screen.
    Passing _LOADING_TOKENS as withhold_tokens must keep MENU from ever
    being pressed on a pass whose own observation currently reads loading,
    however the absence-gate upstream was fooled.
    """
    backend = FakeBackend()
    backend.open()
    rating = ScreenObservation("是否要為挑戰評分 RATE 喜歡 取消", 0.95)
    # Interim frame the absence-gate samples: not loading, so
    # _wait_until_absent falsely reports "cleared" on its first read.
    false_clear = ScreenObservation("HORIZON FESTIVAL", 0.95)
    loading = ScreenObservation("載入中\nLOADING", 0.95)
    pause_menu = ScreenObservation("世界地圖 WORLD MAP", 0.95)
    observations = [rating, false_clear, loading, loading, pause_menu]
    recognizer = ScriptedRecognizer(observations)
    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )

    menu_pressed_while_loading: list[bool] = []
    original_apply_state = backend.apply_state

    def spying_apply_state(state: ControllerState) -> None:
        if GamepadButton.MENU in state.buttons:
            menu_pressed_while_loading.append(
                recognizer.last.contains_any(engine._LOADING_TOKENS)
            )
        original_apply_state(state)

    backend.apply_state = spying_apply_state  # type: ignore[method-assign]

    engine._exit_event()

    assert not any(menu_pressed_while_loading)
    assert backend.current_state == ControllerState()


def test_pulse_until_seen_raises_on_blocking_tokens_like_wait_for(cfg, clock):
    """WARNING 3 parity: _wait_for and _hold_until_active raise RuntimeError
    the instant _BLOCKING_TOKENS are read (e.g. controller disconnect), but
    _pulse_until_seen used to poll guards without ever checking
    _BLOCKING_TOKENS -- a disconnect mid-return burned up to the full
    free_roam_return_timeout_s mashing MENU, then raised a misleading
    TimeoutError instead of the real reason.
    """
    backend = FakeBackend()
    backend.open()
    disconnected = ScreenObservation("控制器已斷線 CONTROLLER DISCONNECTED", 0.95)
    recognizer = ScriptedRecognizer([disconnected])
    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )

    with pytest.raises(RuntimeError, match="Forza blocked automation"):
        engine._pulse_until_seen(GamepadButton.MENU, ("target",), 10.0, "target screen")


def test_wait_until_absent_raises_on_blocking_tokens(cfg, clock):
    """WARNING 3 parity: close the same _BLOCKING_TOKENS gap in
    _wait_until_absent, which previously only checked its own absence
    condition and could burn the full deadline (or silently fall through via
    allow_timeout_fallback) during a controller disconnect.
    """
    backend = FakeBackend()
    backend.open()
    disconnected = ScreenObservation("控制器已斷線 CONTROLLER DISCONNECTED", 0.95)
    recognizer = ScriptedRecognizer([disconnected])
    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )

    with pytest.raises(RuntimeError, match="Forza blocked automation"):
        engine._wait_until_absent(("target",), "target screen", timeout=10.0)


def test_exit_event_survives_a_long_free_roam_reload_without_pressing_menu_into_it(
    cfg, clock
):
    """Regression: leaving an EventLab challenge unloads the event and streams
    the open world back in (measured 20-40s live). The old code budgeted the
    free-roam pause-menu gate by press count (~11-18s wall clock) and pressed
    MENU blindly into the loading screen, toggling the pause menu shut on an
    even count. The fix must (a) survive a reload well past the old budget
    and (b) never press MENU while the loading screen is the active OCR read.
    """
    backend = FakeBackend()
    backend.open()
    rating = ScreenObservation("是否要為挑戰評分 RATE 喜歡 取消", 0.95)
    loading = ScreenObservation("載入中\nLOADING", 0.95)
    # Distinct from both the loading and pause-menu tokens, so it exercises
    # the "cleared but menu not open yet" step between the two waits.
    cleared = ScreenObservation("HORIZON FESTIVAL", 0.95)
    pause_menu = ScreenObservation("世界地圖 WORLD MAP", 0.95)
    # ocr_poll_interval_s=0.5s in the test config -> 50 loading reads is 25s
    # of simulated reload, well past the old ~11-18s budget and comfortably
    # inside the new free_roam_return_timeout_s=90.0 ceiling.
    observations = [rating] + [loading] * 50 + [cleared, cleared, pause_menu]
    recognizer = ScriptedRecognizer(observations)
    engine = AutomationEngine(
        backend,
        [],
        recognizer,
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )

    menu_pressed_while_loading: list[bool] = []
    original_apply_state = backend.apply_state

    def spying_apply_state(state: ControllerState) -> None:
        if GamepadButton.MENU in state.buttons:
            menu_pressed_while_loading.append(
                recognizer.last.contains_any(engine._LOADING_TOKENS)
            )
        original_apply_state(state)

    backend.apply_state = spying_apply_state  # type: ignore[method-assign]

    engine._exit_event()

    assert not any(menu_pressed_while_loading)
    assert backend.current_state == ControllerState()
    # The reload alone (25s) already exceeds the old total budget of a
    # handful of seconds -- this only completes because the gate is now a
    # 90s deadline rather than a 6-press cap.
    assert clock.now > 25.0


def test_cycle_holds_throttle_briefly_before_engaging_the_handbrake(cfg, clock):
    """Regression: the CR challenge opens with an obstacle just ahead.

    Applying the handbrake on the first frame of the timed window pins the
    car short of that obstacle, and an attempt that never gets on it fails
    the event outright. Order must be throttle, brief wait, then handbrake.
    """
    backend = FakeBackend()
    backend.open()
    profile = PROFILES[FarmMode.CR]
    assert profile.handbrake is True
    assert profile.settle_duration_s > 0.0
    assert profile.roll_duration_s > 0.0
    # The stages have to fit inside the timed window, or the handbrake
    # would never engage at all.
    assert (
        profile.settle_duration_s + profile.roll_duration_s
        < profile.run_duration_s
    )

    timeline: list[tuple[float, bool, float]] = []
    original_apply_state = backend.apply_state

    def spying_apply_state(state: ControllerState) -> None:
        if state.throttle > 0.0:
            timeline.append(
                (clock.now, GamepadButton.A in state.buttons, state.throttle)
            )
        original_apply_state(state)

    backend.apply_state = spying_apply_state  # type: ignore[method-assign]
    engine: AutomationEngine

    def advancing_sleep(seconds: float) -> None:
        clock.advance(seconds)
        # Scope the test to the farming phase: stop once the handbrake has
        # had time to engage, so the exit path is not exercised here.
        if clock.now >= profile.settle_duration_s + profile.roll_duration_s + 0.5:
            engine.submit_stop("user")

    engine = AutomationEngine(
        backend,
        [],
        ScriptedRecognizer([_COUNTDOWN]),
        cfg,
        clock=clock,
        sleep=advancing_sleep,
        register_atexit=False,
    )
    engine._profile = profile
    engine._stage = AutomationStage.FARMING
    engine._started_at = clock()
    engine._run_cycle()

    assert timeline, "throttle was never applied"
    # 1/ throttle a little -- the handbrake must not go down before the car
    # has had a chance to move, including through the pre-countdown intro.
    assert not timeline[0][1], "handbrake was applied before the car moved"
    burnout_start = next(t for t, braked, _ in timeline if braked)
    # Throttle is the profile's throttle throughout -- both phases. The only
    # thing that changes at the switch is the handbrake.
    assert all(
        throttle == profile.throttle for _, _, throttle in timeline
    ), "throttle was not held at the profile value throughout"
    # 2/ the wait lasts handbrake_delay_s of the timed window, measured from
    # the live countdown (_hold_until_active returns on the first scripted
    # observation here, so that is t=0).
    assert burnout_start == pytest.approx(
        profile.settle_duration_s + profile.roll_duration_s, abs=0.05
    )
    # 3/ only then does the handbrake engage -- and it stays engaged, at
    # full throttle, for the rest of the run.
    assert all(
        braked and throttle == profile.throttle
        for t, braked, throttle in timeline
        if t >= burnout_start
    )


# The live failure screen, verbatim. Note it still paints the challenge
# title, so it satisfies _RACE_TOKENS on its own.
_FAILED = ScreenObservation(
    "由 MWANZO JOSH 建立的 BIGGEST MONEY GLITCH\n挑戰失敗！\n再試一次？\n"
    "RedBull\n日本30\nPHR-ZN\nRedBull)",
    0.95,
)


def test_failed_challenge_retries_instead_of_running_the_bank_and_exit_path(cfg, clock):
    """Regression: a failed attempt was indistinguishable from a completed
    one, so the exit path ran against the failure screen while the app
    believed it had left and banked the event. It must instead accept the
    screen's 再試一次 prompt and drive the attempt again.
    """
    backend = FakeBackend()
    backend.open()
    cleared = ScreenObservation("由 MWANZO JOSH 建立的 BIGGEST MONEY GLITCH", 0.95)
    presses: list[GamepadButton] = []
    original_apply_state = backend.apply_state

    def spying_apply_state(state: ControllerState) -> None:
        presses.extend(state.buttons)
        original_apply_state(state)

    backend.apply_state = spying_apply_state  # type: ignore[method-assign]
    engine = AutomationEngine(
        backend,
        [],
        ScriptedRecognizer([_COUNTDOWN, _FAILED, cleared]),
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )
    engine._profile = PROFILES[FarmMode.CR]
    engine._stage = AutomationStage.FARMING
    engine._started_at = clock()
    engine._run_cycle()

    # The retry prompt was accepted...
    assert GamepadButton.A in presses
    # ...and the exit-to-bank sequence never ran: it is keyed on DPAD_DOWN
    # to decline the rating, which only the completed path presses.
    assert GamepadButton.DPAD_DOWN not in presses
    assert GamepadButton.MENU not in presses
    # Nothing was banked, so the cycle must not be counted as one.
    assert engine.status().cycle_count == 0
    assert engine.status().stop_reason is None
    assert backend.current_state == ControllerState()


def test_failed_challenge_retry_is_not_satisfied_by_the_still_visible_title(cfg, clock):
    """The failure screen keeps painting "BIGGEST MONEY GLITCH", which is a
    _RACE_TOKEN. Verifying the retry against those tokens would pass
    instantly without the prompt ever being dismissed, so the gate must be
    the prompt's *disappearance*.
    """
    assert _FAILED.contains_any(AutomationEngine._RACE_TOKENS)
    assert not _FAILED.contains_any(AutomationEngine._ACTIVE_RACE_TOKENS)

    backend = FakeBackend()
    backend.open()
    engine = AutomationEngine(
        backend,
        [],
        ScriptedRecognizer([_FAILED]),  # prompt never clears
        cfg,
        clock=clock,
        sleep=lambda seconds: clock.advance(seconds),
        register_atexit=False,
    )
    engine._profile = PROFILES[FarmMode.CR]
    with pytest.raises(TimeoutError, match="challenge failed prompt"):
        engine._retry_failed_event()


def test_failure_screen_no_longer_satisfies_the_rating_gate(cfg):
    """The failure screen carries "取消" (Cancel), which every dialog in the
    game carries. Matching it as a rating prompt is what let the exit path
    believe it had reached the rating dialog on a failed attempt.
    """
    failed = ScreenObservation("挑戰失敗\n繼續\n取消", 0.95)
    assert failed.contains_any(AutomationEngine._FAILURE_TOKENS)
    assert not failed.contains_any(AutomationEngine._RATING_TOKENS)
    # Tokens match as substrings of the whole frame, so bare "RATE" was
    # satisfied by the HUD word ACCELERATE alone.
    assert not ScreenObservation("ACCELERATE TO 100", 0.95).contains_any(
        AutomationEngine._RATING_TOKENS
    )
    # The real prompt still matches.
    assert ScreenObservation("是否要為挑戰評分", 0.95).contains_any(
        AutomationEngine._RATING_TOKENS
    )


def test_stop_terminates_the_owner_loop_instead_of_spinning_another_cycle(cfg):
    """Regression: _navigate_and_loop exits only on _stop_requested, but
    _stop() did not set it -- so a guard firing or a failed challenge left
    the loop free to start another cycle against a just-closed backend.
    """
    backend = FakeBackend()
    backend.open()
    engine = AutomationEngine(
        backend, [], ScriptedRecognizer(), cfg, register_atexit=False
    )
    engine._stop("window closed")
    assert engine._stop_requested.is_set()
    # A fresh start must still be possible afterwards.
    engine.submit_start(PROFILES[FarmMode.CR])
    assert not engine._stop_requested.is_set()
