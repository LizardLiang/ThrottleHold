"""Live CR endurance test through the persistent development gamepad.

Runs multiple independent automation sessions and captures/inspects the Forza
window every two seconds. This is intentionally a development tool, not part of
the packaged application.
"""

from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from pathlib import Path

from PIL import ImageStat

from throttlehold.automation import AutomationEngine, AutomationStage
from throttlehold.automation_profiles import FarmMode, PROFILES
from throttlehold.backends.base import ControllerState, GamepadButton
from throttlehold.config import Config
from throttlehold.screen import WindowOcrRecognizer

HOST = "127.0.0.1"
PORT = 47655
BUTTON_NAMES = {
    GamepadButton.A: "a",
    GamepadButton.B: "b",
    GamepadButton.X: "x",
    GamepadButton.Y: "y",
    GamepadButton.DPAD_UP: "up",
    GamepadButton.DPAD_DOWN: "down",
    GamepadButton.DPAD_LEFT: "left",
    GamepadButton.DPAD_RIGHT: "right",
    GamepadButton.LEFT_SHOULDER: "lb",
    GamepadButton.RIGHT_SHOULDER: "rb",
    GamepadButton.MENU: "menu",
    GamepadButton.VIEW: "view",
}


def send(command: dict[str, object]) -> dict[str, object]:
    with socket.create_connection((HOST, PORT), timeout=5) as connection:
        connection.sendall((json.dumps(command) + "\n").encode())
        response = json.loads(connection.makefile("r", encoding="utf-8").readline())
    if not response.get("ok"):
        raise RuntimeError(str(response))
    return response


class PersistentRemoteBackend:
    name = "persistent-live-pad"
    requires_focus = False
    supports_analog = True
    supports_automation = True

    def open(self) -> None:
        pass

    def apply_state(self, state: ControllerState) -> None:
        send(
            {
                "action": "state",
                "throttle": state.throttle,
                # Forwarded because ControllerState carries them now; a
                # backend that silently dropped them would make a live test
                # diverge from what the packaged vgamepad backend does.
                "brake": state.brake,
                "steer": state.steer,
                "buttons": [BUTTON_NAMES[button] for button in state.buttons],
            }
        )

    def release(self) -> None:
        self.apply_state(ControllerState())

    def close(self) -> None:
        self.release()


def press(name: str, settle: float = 0.8, duration: float = 0.15) -> None:
    send({"action": "press", "button": name, "settle": settle, "duration": duration})


def monitor_frames(
    cfg: Config,
    engine_ref: list[AutomationEngine | None],
    output: Path,
    stop: threading.Event,
    failures: list[str],
) -> None:
    import win32gui
    from PIL import ImageGrab

    def capture(path: Path) -> None:
        hwnd = win32gui.FindWindow(None, "Forza Horizon 6")
        if not hwnd:
            raise RuntimeError("Forza Horizon 6 window not found")
        left, top = win32gui.ClientToScreen(hwnd, (0, 0))
        rect = win32gui.GetClientRect(hwnd)
        ImageGrab.grab(
            (left, top, left + rect[2], top + rect[3]),
            all_screens=True,
        ).convert("RGB").save(path, quality=65)

    recognizer = WindowOcrRecognizer(cfg)
    log_path = output / "visual-log.jsonl"
    frame = 0
    blank_streak = 0
    while not stop.is_set():
        started = time.monotonic()
        destination = output / f"frame-{frame:05d}.jpg"
        try:
            capture(destination)
            from PIL import Image

            with Image.open(destination) as image:
                stat = ImageStat.Stat(image.convert("L").resize((64, 36)))
                spread = stat.extrema[0][1] - stat.extrema[0][0]
            observation = recognizer.observe()
            normalized = observation.normalized
            blank_streak = blank_streak + 1 if spread < 8 else 0
            if blank_streak >= 5:
                failures.append(f"five visually blank frames ending at frame {frame}")
            if any(
                token in normalized
                for token in (
                    "控制器已斷線",
                    "CONTROLLERDISCONNECTED",
                    "請重新連接控制器",
                    "此功能尚未解鎖",
                    "FEATURENOTUNLOCKED",
                    "STEAM-FORZAHORIZON",
                    "STORE.STEAMPOWERED.COM",
                )
            ):
                failures.append(f"controller disconnect dialog at frame {frame}")
            engine = engine_ref[0]
            status = None if engine is None else engine.status()
            record = {
                "frame": frame,
                "monotonic": started,
                "stage": None if status is None else status.stage.value,
                "cycle": None if status is None else status.cycle_count,
                "confidence": observation.confidence,
                "text": observation.text[:300],
                "spread": spread,
                "failures": list(failures),
            }
        except Exception as exc:
            failures.append(f"visual monitor frame {frame}: {exc}")
            record = {"frame": frame, "monotonic": started, "error": str(exc)}
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(
            f"VISUAL frame={frame} stage={record.get('stage')} "
            f"cycle={record.get('cycle')} spread={record.get('spread')} "
            f"failures={len(failures)}",
            flush=True,
        )
        frame += 1
        stop.wait(max(0.0, 2.0 - (time.monotonic() - started)))


def run_session(
    number: int,
    target_cycles: int,
    cfg: Config,
    engine_ref: list[AutomationEngine | None],
    failures: list[str],
) -> None:
    engine = AutomationEngine(
        PersistentRemoteBackend(),
        [],
        WindowOcrRecognizer(cfg),
        cfg,
        register_atexit=False,
    )
    engine_ref[0] = engine
    owner_stop = threading.Event()
    owner = threading.Thread(target=engine.run, args=(owner_stop,), daemon=True)
    owner.start()
    engine.submit_start(PROFILES[FarmMode.CR])
    deadline = time.monotonic() + 360
    last = None
    try:
        while time.monotonic() < deadline:
            status = engine.status()
            state = (status.stage.value, status.cycle_count, status.last_error)
            if state != last:
                print(
                    f"SESSION {number} stage={state[0]} cycles={state[1]} "
                    f"error={ascii(state[2])}",
                    flush=True,
                )
                last = state
            if failures:
                raise RuntimeError(failures[-1])
            if status.stage == AutomationStage.ERROR:
                raise RuntimeError(status.last_error or "automation error")
            if status.cycle_count >= target_cycles:
                engine.submit_stop(f"session {number} complete")
                return
            time.sleep(0.2)
        raise TimeoutError(f"session {number} exceeded six minutes")
    finally:
        time.sleep(1)
        owner_stop.set()
        owner.join(10)
        engine_ref[0] = None


def wait_for_text(
    cfg: Config,
    tokens: tuple[str, ...],
    label: str,
    timeout: float = 30.0,
    absent: bool = False,
) -> str:
    recognizer = WindowOcrRecognizer(cfg)
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        observation = recognizer.observe()
        last = observation.normalized
        found = any(token in last for token in tokens)
        if found != absent:
            print(f"OCR GATE {label}: confirmed", flush=True)
            return observation.text
        time.sleep(0.5)
    condition = "disappear" if absent else "appear"
    raise TimeoutError(
        f"OCR gate {label}: expected {tokens!r} to {condition}; last={last[:240]!r}"
    )


def press_until_text(
    cfg: Config,
    button: str,
    tokens: tuple[str, ...],
    label: str,
    attempts: int = 3,
) -> str:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        press(button, settle=1.5)
        try:
            return wait_for_text(cfg, tokens, label, timeout=2.0)
        except TimeoutError as exc:
            last_error = exc
            print(f"OCR GATE {label}: retry {attempt}/{attempts}", flush=True)
    assert last_error is not None
    raise last_error


def exit_event_to_pause(session: int, cfg: Config) -> None:
    # A completed cycle has already pressed B to start the next attempt.
    # Wait for the restarted challenge itself before opening its pause menu.
    # Do not hard-code a vehicle: EventLab challenges can retain or replace
    # the player's car.
    wait_for_text(
        cfg,
        ("剩餘時間", "TIMEREMAINING", "目標", "TARGET"),
        "restarted challenge timer",
        timeout=25,
    )
    press("menu", 1.5)
    wait_for_text(
        cfg,
        ("退出賽", "EXITEVENT", "重新開始", "RESTART"),
        "in-event pause (car name recorded, event actions present)",
        timeout=6,
    )
    press("right", 0.4)
    press("a", 0.6)
    press("a", 1.0)
    wait_for_text(
        cfg,
        ("退出賽", "EXITEVENT", "重新開始", "RESTART"),
        "event-only pause actions removed",
        timeout=12,
        absent=True,
    )
    wait_for_text(
        cfg,
        ("是否要為挑戰評分", "RATE", "喜歡", "取消"),
        "challenge rating dialog",
        timeout=8,
    )
    press("down", 0.25)
    press("down", 0.25)
    press("a", 1.0)
    # Rating dismissal returns to EventLab route selection. Back once to the
    # Create screen and once more to free roam before reopening the pause menu.
    press("b", 1.0)
    press("b", 2.0)
    press_until_text(
        cfg,
        "menu",
        ("離開遊戲", "LEAVEGAME", "世界地圖", "WORLDMAP"),
        "free-roam pause opened",
    )
    wait_for_text(
        cfg,
        ("離開遊戲", "LEAVEGAME"),
        "free-roam pause (car name recorded, Leave Game present)",
        timeout=8,
    )
    wait_for_text(cfg, ("世界地圖", "WORLDMAP"), "free-roam World Map")
    print(f"SESSION {session} full event exit and pause-menu return complete", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sessions", type=int, default=5)
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--output", default="artifacts/live-endurance")
    args = parser.parse_args()
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    for old in output.glob("frame-*.jpg"):
        old.unlink()
    (output / "visual-log.jsonl").unlink(missing_ok=True)

    cfg = Config.load(Path("config.toml"), Path("C:/tmp/throttlehold-no-user.toml"))
    engine_ref: list[AutomationEngine | None] = [None]
    failures: list[str] = []
    monitor_stop = threading.Event()
    monitor = threading.Thread(
        target=monitor_frames,
        args=(cfg, engine_ref, output, monitor_stop, failures),
        daemon=True,
    )
    monitor.start()
    try:
        for session in range(1, args.sessions + 1):
            run_session(session, args.cycles, cfg, engine_ref, failures)
            exit_event_to_pause(session, cfg)
        if failures:
            raise RuntimeError(failures[-1])
        print(
            f"ENDURANCE PASS sessions={args.sessions} "
            f"cycles={args.sessions * args.cycles}",
            flush=True,
        )
        return 0
    finally:
        monitor_stop.set()
        monitor.join(10)
        PersistentRemoteBackend().release()


if __name__ == "__main__":
    raise SystemExit(main())
