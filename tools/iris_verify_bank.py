"""End-to-end check that one automation cycle actually credits the payout.

Runs a single cycle through the real engine and watches for the post-exit
reward summary, which is the only place the challenge payout is shown.

Development tool only.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path

from throttlehold.automation import AutomationEngine, AutomationStage
from throttlehold.automation_profiles import FarmMode, PROFILES
from throttlehold.config import Config
from throttlehold.screen import WindowOcrRecognizer

from live_endurance_test import PersistentRemoteBackend, monitor_frames

REWARD_RE = re.compile(r"(挑戰完成|點數|VIP\s*獎勵)[^\d]{0,12}([\d,]{4,})")


def main() -> int:
    output = Path("artifacts/iris-bank")
    output.mkdir(parents=True, exist_ok=True)
    for old in output.glob("frame-*.jpg"):
        old.unlink()
    (output / "visual-log.jsonl").unlink(missing_ok=True)

    cfg = Config.load(Path("config.toml"), Path("C:/tmp/throttlehold-no-user.toml"))
    engine = AutomationEngine(
        PersistentRemoteBackend(), [], WindowOcrRecognizer(cfg), cfg, register_atexit=False
    )
    engine_ref: list[AutomationEngine | None] = [engine]
    failures: list[str] = []
    monitor_stop = threading.Event()
    monitor = threading.Thread(
        target=monitor_frames,
        args=(cfg, engine_ref, output, monitor_stop, failures),
        daemon=True,
    )
    monitor.start()

    owner_stop = threading.Event()
    owner = threading.Thread(target=engine.run, args=(owner_stop,), daemon=True)
    owner.start()
    engine.submit_start(PROFILES[FarmMode.CR])

    deadline = time.monotonic() + 300
    last = None
    try:
        while time.monotonic() < deadline:
            status = engine.status()
            state = (status.stage.value, status.cycle_count, status.last_error)
            if state != last:
                print(f"STAGE {state[0]} cycles={state[1]} err={ascii(state[2])}", flush=True)
                last = state
            if status.stage == AutomationStage.ERROR:
                print(f"ENGINE ERROR: {status.last_error}", flush=True)
                break
            # One completed cycle means the exit path has run; the reward
            # summary is painted during the re-entry navigation.
            if status.cycle_count >= 1 and status.stage == AutomationStage.NAVIGATING:
                print("CYCLE BANKED - watching for reward summary", flush=True)
                time.sleep(6)
                break
            time.sleep(0.2)
        engine.submit_stop("verification complete")
    finally:
        time.sleep(1.5)
        owner_stop.set()
        owner.join(10)
        monitor_stop.set()
        monitor.join(10)
        PersistentRemoteBackend().release()

    log = (output / "visual-log.jsonl").read_text(encoding="utf-8")
    hits = REWARD_RE.findall(log)
    print(f"REWARD MATCHES: {hits}", flush=True)
    print(f"FAILURES: {failures}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
