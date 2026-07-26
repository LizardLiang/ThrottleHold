"""Live probe for the CR challenge's drive-onto-the-stone manoeuvre.

The packaged automation holds RT + A from a standstill, which scores nothing on
this blueprint: the car has to be driven onto a rock in front of the spawn
first. This tool enters the event through the normal navigation path, then
applies a parameterised manoeuvre while recording frames and the on-screen
skill score, so the manoeuvre can be found empirically instead of guessed.

Development tool only -- not packaged with the app.

    python tools/iris_stone_probe.py --forward 30 --label recon
    python tools/iris_stone_probe.py --forward 3.5 --steer -0.2 --label try1
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from pathlib import Path

from throttlehold.automation import AutomationEngine, AutomationStage
from throttlehold.automation_profiles import FarmMode, PROFILES
from throttlehold.backends.base import ControllerState, GamepadButton
from throttlehold.config import Config
from throttlehold.screen import WindowOcrRecognizer

from live_endurance_test import PersistentRemoteBackend, send

SCORE_RE = re.compile(r"目前[：:]\s*([\d,]+)")
TIME_RE = re.compile(r"剩餘時間[：:]\s*(\d+:\d+\.\d+)")


def capture(path: Path) -> None:
    import win32gui
    from PIL import ImageGrab

    hwnd = win32gui.FindWindow(None, "Forza Horizon 6")
    if not hwnd:
        raise RuntimeError("Forza Horizon 6 window not found")
    left, top = win32gui.ClientToScreen(hwnd, (0, 0))
    rect = win32gui.GetClientRect(hwnd)
    ImageGrab.grab(
        (left, top, left + rect[2], top + rect[3]), all_screens=True
    ).convert("RGB").save(path, quality=70)


def recorder(output: Path, stop: threading.Event, cfg: Config, log: list[dict]) -> None:
    """Frames at ~2Hz; OCR is far slower so it runs opportunistically."""
    recognizer = WindowOcrRecognizer(cfg)
    frame = 0
    while not stop.is_set():
        started = time.monotonic()
        path = output / f"f{frame:04d}.jpg"
        entry: dict[str, object] = {"frame": frame, "t": started}
        try:
            capture(path)
            observation = recognizer.observe()
            text = observation.text
            entry["score"] = (m.group(1) if (m := SCORE_RE.search(text)) else None)
            entry["clock"] = (m.group(1) if (m := TIME_RE.search(text)) else None)
            entry["text"] = text[:200]
        except Exception as exc:
            entry["error"] = str(exc)
        log.append(entry)
        print(
            f"F{frame:04d} score={entry.get('score')} clock={entry.get('clock')}",
            flush=True,
        )
        frame += 1
        stop.wait(max(0.0, 0.5 - (time.monotonic() - started)))


def drive(throttle: float, steer: float, buttons: set[str], brake: float = 0.0) -> None:
    send(
        {
            "action": "state",
            "throttle": throttle,
            "brake": brake,
            "steer": steer,
            "buttons": sorted(buttons),
        }
    )


def phase(label: str, seconds: float, **state) -> None:
    if seconds <= 0:
        return
    print(f"PHASE: {label} for {seconds}s {state}", flush=True)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        drive(
            state.get("throttle", 0.0),
            state.get("steer", 0.0),
            set(state.get("buttons", ())),
            state.get("brake", 0.0),
        )
        time.sleep(0.05)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--creep-throttle", type=float, default=0.3, help="partial throttle to settle onto the block")
    parser.add_argument("--creep", type=float, default=2.0, help="seconds of partial throttle")
    parser.add_argument("--hold", type=float, default=26.0, help="seconds of full throttle + brake burnout")
    parser.add_argument("--steer", type=float, default=0.0, help="left stick X, -1..1")
    parser.add_argument("--label", default="try")
    parser.add_argument(
        "--handbrake",
        action="store_true",
        help="hold A instead of LT during the burnout phase",
    )
    parser.add_argument(
        "--in-event",
        action="store_true",
        help="already at a challenge result screen: restart with B instead of navigating menus",
    )
    args = parser.parse_args()

    output = Path("artifacts/stone") / args.label
    output.mkdir(parents=True, exist_ok=True)
    for old in output.glob("f*.jpg"):
        old.unlink()

    cfg = Config.load(Path("config.toml"), Path("C:/tmp/throttlehold-no-user.toml"))
    backend = PersistentRemoteBackend()
    engine = AutomationEngine(
        backend, [], WindowOcrRecognizer(cfg), cfg, register_atexit=False
    )
    engine._profile = PROFILES[FarmMode.CR]
    engine._stage = AutomationStage.NAVIGATING

    if args.in_event:
        print("NAV: restarting challenge in place", flush=True)
        engine._pulse(GamepadButton.B)
    else:
        print("NAV: entering event", flush=True)
        engine._navigate_to_event()
    print("NAV: waiting for live countdown", flush=True)
    engine._hold_until_active(ControllerState())
    print("GO: countdown live", flush=True)

    stop = threading.Event()
    log: list[dict] = []
    thread = threading.Thread(target=recorder, args=(output, stop, cfg, log), daemon=True)
    thread.start()
    try:
        # Creep up to the block on part throttle, then hold full throttle
        # against the brake so the wheels spin in place on it.
        phase("creep onto block", args.creep, throttle=args.creep_throttle, steer=args.steer)
        if args.handbrake:
            phase("throttle+handbrake burnout", args.hold, throttle=1.0, buttons=("a",))
        else:
            phase("throttle+brake burnout", args.hold, throttle=1.0, brake=1.0)
    finally:
        drive(0.0, 0.0, set())
        time.sleep(4)
        stop.set()
        thread.join(10)
        (output / "log.json").write_text(
            json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    scores = [e.get("score") for e in log if e.get("score")]
    print(f"DONE label={args.label} frames={len(log)} scores={scores[:40]}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
