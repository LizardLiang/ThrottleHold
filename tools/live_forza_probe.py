"""Persistent, local-only Forza controller probe used during development.

The server owns one virtual Xbox pad for its entire lifetime so Forza does not
show a controller-disconnected dialog between individual experiments.

Examples:
    python tools/live_forza_probe.py --serve
    python tools/live_forza_probe.py --press a
    python tools/live_forza_probe.py --capture C:\tmp\forza.png
    python tools/live_forza_probe.py --shutdown
"""

from __future__ import annotations

import argparse
import json
import socket
import time
from pathlib import Path

HOST = "127.0.0.1"
PORT = 47655


def _send(command: dict[str, object]) -> int:
    with socket.create_connection((HOST, PORT), timeout=5) as connection:
        connection.sendall((json.dumps(command) + "\n").encode())
        response = connection.makefile("r", encoding="utf-8").readline()
    print(response.rstrip())
    return 0 if json.loads(response).get("ok") else 1


def _capture(path: str) -> tuple[int, int]:
    import win32gui
    from PIL import ImageGrab

    hwnd = win32gui.FindWindow(None, "Forza Horizon 6")
    if not hwnd:
        raise RuntimeError("Forza Horizon 6 window not found")
    left, top = win32gui.ClientToScreen(hwnd, (0, 0))
    rect = win32gui.GetClientRect(hwnd)
    image = ImageGrab.grab(
        (left, top, left + rect[2], top + rect[3]),
        all_screens=True,
    )
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(destination)
    return image.size


def _serve() -> int:
    import vgamepad as vg
    import win32gui

    buttons = {
        "a": vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
        "b": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
        "x": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
        "y": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
        "up": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
        "down": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
        "left": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
        "right": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
        "lb": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
        "rb": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
        "menu": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
        "view": vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
    }
    pad = vg.VX360Gamepad()
    try:
        with socket.socket() as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((HOST, PORT))
            server.listen()
            while True:
                connection, _address = server.accept()
                with connection:
                    # Parsing must never escape this block. This server owns
                    # the only virtual pad for the whole run; if it exits, the
                    # finally below resets the pad and Forza raises its
                    # controller-disconnected dialog, invalidating a live test.
                    # A bare connect/disconnect (health check, port probe)
                    # yields "" here, which json.loads rejects.
                    try:
                        line = connection.makefile("r", encoding="utf-8").readline()
                    except Exception:
                        continue
                    if not line.strip():
                        continue
                    try:
                        request = json.loads(line)
                    except Exception as exc:
                        connection.sendall(
                            (json.dumps({"ok": False, "error": f"bad request: {exc}"}) + "\n").encode()
                        )
                        continue
                    try:
                        action = request["action"]
                        if action == "press":
                            name = str(request["button"]).lower()
                            hwnd = win32gui.FindWindow(None, "Forza Horizon 6")
                            if not hwnd:
                                raise RuntimeError("Forza Horizon 6 window not found")
                            win32gui.ShowWindow(hwnd, 9)
                            try:
                                win32gui.SetForegroundWindow(hwnd)
                            except Exception:
                                # Virtual-gamepad input does not require focus. Windows
                                # sometimes denies foreground activation to a background
                                # development probe even while Forza remains visible.
                                pass
                            time.sleep(0.25)
                            pad.press_button(buttons[name])
                            pad.update()
                            time.sleep(float(request.get("duration", 0.15)))
                            pad.reset()
                            pad.update()
                            time.sleep(float(request.get("settle", 0.8)))
                            result: dict[str, object] = {"ok": True, "button": name}
                        elif action == "capture":
                            size = _capture(str(request["path"]))
                            result = {"ok": True, "size": size}
                        elif action == "hold_cr":
                            pad.right_trigger_float(1.0)
                            pad.press_button(vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                            pad.update()
                            time.sleep(float(request["seconds"]))
                            pad.reset()
                            pad.update()
                            result = {"ok": True}
                        elif action == "state":
                            pad.reset()
                            pad.right_trigger_float(float(request.get("throttle", 0.0)))
                            # LT is brake/reverse -- needed to back up for a
                            # run-up at the block the CR challenge parks against.
                            pad.left_trigger_float(float(request.get("brake", 0.0)))
                            steer = float(request.get("steer", 0.0))
                            if steer:
                                pad.left_joystick_float(
                                    x_value_float=max(-1.0, min(1.0, steer)),
                                    y_value_float=0.0,
                                )
                            for name in request.get("buttons", []):
                                pad.press_button(buttons[str(name)])
                            pad.update()
                            result = {"ok": True}
                        elif action == "shutdown":
                            result = {"ok": True}
                            connection.sendall((json.dumps(result) + "\n").encode())
                            break
                        else:
                            raise ValueError(f"unknown action: {action}")
                    except Exception as exc:
                        pad.reset()
                        pad.update()
                        result = {"ok": False, "error": str(exc)}
                    connection.sendall((json.dumps(result) + "\n").encode())
    finally:
        pad.reset()
        pad.update()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--serve", action="store_true")
    group.add_argument(
        "--press",
        choices=("a", "b", "x", "y", "up", "down", "left", "right", "lb", "rb", "menu", "view"),
    )
    group.add_argument("--capture")
    group.add_argument("--hold-cr", type=float, metavar="SECONDS")
    group.add_argument("--shutdown", action="store_true")
    args = parser.parse_args()
    if args.serve:
        return _serve()
    if args.press:
        return _send({"action": "press", "button": args.press})
    if args.capture:
        return _send({"action": "capture", "path": args.capture})
    if args.hold_cr is not None:
        return _send({"action": "hold_cr", "seconds": args.hold_cr})
    return _send({"action": "shutdown"})


if __name__ == "__main__":
    raise SystemExit(main())
