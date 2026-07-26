# ThrottleHold

A standalone Windows GUI tool that holds a throttle input into **Forza Horizon 6** for
unattended AFK farming. Throttle only — no steering, brake, or handbrake in this build.

> ## ⚠️ Read this before running the app
>
> **1. ViGEmBus driver — one-time admin install required.**
> The virtual-gamepad backend (the primary, recommended mechanism) is built on
> [ViGEmBus](https://github.com/ViGEm/ViGEmBus) via the `vgamepad` Python package. Installing
> `vgamepad` (`pip install vgamepad`, already covered by `pip install -e .[dev]` for this
> project) does **not** install the driver itself. Before the virtual-gamepad backend will
> work, you must install ViGEmBus once, as an administrator:
>
> 1. Download the latest ViGEmBus installer from the
>    [ViGEmBus releases page](https://github.com/ViGEm/ViGEmBus/releases).
> 2. Run the installer with administrator privileges. No reboot is normally required.
> 3. Launch ThrottleHold — the backend dropdown will show **"vgamepad — ready"** once the
>    driver is detected. If it still shows unavailable, see Troubleshooting below.
>
> If ViGEmBus is not installed, ThrottleHold will **not** crash and will **not** silently fall
> back to the keyboard backend — it will show the virtual-gamepad option as unavailable with an
> explanation, and refuse to start a hold on it until the driver is present.
>
> **2. OFFLINE / SOLO ONLY.**
> **Do not run this tool in online modes, Rivals, or any leaderboard-affecting mode.**
> Synthesizing sustained input is appropriate only for solo/offline free-roam AFK farming.
> Running it online is a Terms of Service risk this project makes no attempt to evade or hide
> from — don't do it.

---

## What this is

* **Primary mechanism — virtual Xbox 360 gamepad.** ThrottleHold presents a virtual controller
  to Windows via ViGEmBus and holds its right trigger at an analog level. Forza reads this
  exactly like a real controller. This does **not** require the game window to hold foreground
  focus, because a virtual pad is a device, not a window-message source — you can alt-tab away,
  work in another window, and the hold keeps going.
* **Fallback mechanism — scancode `W` key-down.** A hardware-scancode key-down via Windows'
  `SendInput`, explicitly labelled **experimental** in the GUI. DirectX titles commonly ignore
  synthesized keyboard input, and FH6 may simply not react to this path at all — it exists as a
  documented fallback, not the product. Unlike the gamepad backend, this one only works while
  the game window holds foreground focus, and it is on/off only (no analog level).
* **Three independent safety guards**, any combination of which can be enabled:
  * **Panic hotkey** (default `Ctrl+Alt+Space`) — stops the hold instantly, works while the game
    has focus.
  * **Game window watchdog** — stops the hold if no window titled like Forza Horizon can be
    found (e.g. you close the game).
  * **Physical input takeover** — stops the hold the moment you touch your real keyboard,
    mouse, or a real physical gamepad while the game is in the foreground, so you always have
    instant manual control back. This guard is grace-gated for a couple of seconds after start
    (so the very click that starts the hold doesn't immediately stop it) and is built to ignore
    ThrottleHold's own virtual pad rather than mistake it for a takeover.

## Screen-aware farming profiles

The `vgamepad` backend also exposes three OCR-guided offline farming modes.
They use the same virtual Xbox 360 controller and the same guaranteed-release
and guard paths as manual hold:

| Mode | Input | Required preparation |
|---|---|---|
| CR | EventLab `321 498 516`; RT + A/handbrake for the full 30s, then exit to bank | Horizon Solo/offline; set difficulty/assists first; from free roam, open the pause menu and leave the World Map tile selected. Keep Forza focused — the app types the share code. |
| SP | EventLab `122 697 651`; RT; ~23s | Fully upgraded Subaru Impreza 22B STI; pause menu open on World Map |
| XP | RT; ~40s | XP-perk car parked at a Time Attack entrance, then open pause menu |

Automation is available only with `vgamepad`. It captures the visible Forza
client area, recognizes Traditional Chinese or English UI markers, and stops
instead of guessing when a required screen cannot be recognized. Run
borderless-windowed with Forza visible and foreground. The scancode fallback
remains manual-throttle-only.

**A cycle exits the event; it does not restart in place.** The challenge payout
is only credited when you leave the event, so each cycle runs the timed window,
lets the clock expire, exits through the in-event pause menu, and re-enters.
Restarting with B loops forever and banks nothing — cycle counts rise while the
balance never moves.

**The timed window is anchored to the live countdown**, not to when the cycle
starts. The challenge title is painted on the intro card well before the clock
starts, so anchoring to cycle start spends most of the scored window on the
intro and leaves the car coasting through the rest.

**Keep Forza focused.** Everything except the share code is driven through the
virtual pad and needs no focus. The share code is typed on the keyboard, which
Windows delivers to whichever window is focused — so automation waits for the
game to hold focus and refuses rather than typing the code, its clearing
backspaces and Enter into another window. It never steals focus itself.

## Safety design

**Guaranteed release.** A stuck throttle in an unattended AFK session is the worst possible
failure mode of this app, so release is layered three ways:

1. The engine's own tick loop runs inside `try/finally` — any exit from the loop releases.
2. `atexit` — registered at engine construction, so even an unclean process exit releases.
3. Qt's `aboutToQuit` plus the main window's `closeEvent` — releases on every GUI quit path
   (window close, Alt+F4, taskbar close) with a bounded join on the engine's owner thread.

Release is idempotent everywhere: calling it a second time (or calling it having never started)
is always a safe no-op, never an error.

**Single owner thread.** Exactly one thread ever touches a backend — the engine's own thread.
The GUI and every guard submit commands (`start`, `stop`, `set_level`) through a queue instead
of calling backend methods directly, so a backend race is structurally impossible.

## Installation

Requires Python ≥ 3.11, Windows, and (for the primary backend) ViGEmBus — see the warning
above.

```powershell
cd ThrottleHold
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

## Running

```powershell
throttlehold
# or: python -m throttlehold
```

**Language** — the top dropdown switches the app's own labels between English and 繁體中文
(Traditional Chinese) live, without restarting or losing the event log; the choice persists like
any other setting. This is independent of the game's language: the OCR tokens automation matches
against Forza's menus already cover both, so zh-TW UI and an English game (or vice versa) work
fine. The event log stays English on purpose — it quotes engine stop reasons and backend
exception text verbatim.

Settings (throttle level, backend choice, panic hotkey, guard toggles, language) persist across runs in
`%APPDATA%\ThrottleHold\config.toml`. All timing thresholds (tick interval, grace period, poll
intervals) live in the shipped `config.toml` at the repo root — nothing is hardcoded in source.

**Always-on-top** only helps in borderless-windowed mode; exclusive fullscreen will cover the
ThrottleHold window entirely. That's fine — the virtual-gamepad backend and the panic hotkey
both keep working without the window being visible.

## Building a standalone exe

```powershell
.\build.ps1
```

Produces `dist\ThrottleHold.exe` (~41 MB, onefile, no console window). The script checks build
dependencies, runs the test suite, and refuses to build if anything is missing.

**`vgamepad` must be installed in the build environment.** It ships `ViGEmClient.dll` as package
*data*, and PyInstaller's dependency analysis only walks imports — so a build without `vgamepad`
present succeeds and silently produces an exe whose virtual-gamepad backend reports "unavailable"
forever. `build.ps1` guards against exactly this; don't bypass it by calling `pyinstaller`
directly.

The build config lives in `ThrottleHold.spec`. Two entries there are load-bearing:
`collect_all("vgamepad")` (the DLL above) and the `pynput.*._win32` hidden imports (pynput
resolves its platform backend dynamically, so the panic hotkey and physical-input guard — both
safety features — would be missing from the bundle without them).

Because the exe is built with `console=False`, a startup crash produces no visible traceback.
If it ever fails to launch, rebuild with `console=True` in `ThrottleHold.spec` to see why.

## Verification

### Unit tests (no game, no ViGEmBus driver required)

```powershell
pytest
```

Every hardware-touching class (real XInput/pynput/win32gui/SendInput/vgamepad calls) sits
behind an injectable protocol; the test suite exercises the engine state machine, both real
backends' `probe()`/bookkeeping paths, and all three guards entirely against fakes. This suite
is expected to pass with no game running and no ViGEmBus driver installed at all.

### Bench verification (no game — do this before ever launching Forza)

1. Install ViGEmBus (see above) and run `throttlehold`.
2. Confirm the backend dropdown shows **"vgamepad — ready"**.
3. Open Windows' **Game Controllers** panel (`joy.cpl`) and find the new virtual Xbox 360
   controller.
4. In ThrottleHold, set the throttle slider to 60% and press START.
5. In `joy.cpl`, open the virtual controller's properties and confirm the Z / right-trigger axis
   moves to and holds at the corresponding position.

This proves the injection path works completely independently of Forza, and is the
single highest-value test to run before ever launching the game.

### Live verification (offline / solo FH6 only)

1. Get a car onto a straight, open road in a solo/offline session.
2. Start a hold at 100% and confirm the car accelerates.
3. With the hold still active, test each enabled guard in turn:
   * Press the panic hotkey while the game has focus — the car should stop accelerating
     immediately.
   * Alt-F4 the game — the hold should end and report "game window lost".
   * Touch your physical controller or keyboard/mouse while the game has focus — the hold
     should end and report "physical input".

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| "vgamepad — unavailable: vgamepad package not installed" | Run `pip install vgamepad` (included in `.[dev]`/base deps here). |
| "vgamepad — unavailable: ViGEmBus driver not installed or not running" | Install ViGEmBus as administrator (see above), then restart ThrottleHold. |
| Virtual pad shows up in `joy.cpl` and its trigger moves, but FH6 doesn't react | Check FH6 hasn't locked its control scheme to keyboard-only in Settings → Controls. |
| Scancode `W` backend does nothing in-game | Expected — this is the documented, experimental fallback. Use the gamepad backend. |
| On-screen button prompts in FH6 switch to controller icons as soon as ThrottleHold opens | Expected side effect of the virtual pad being present, not a bug. |

## Non-goals

Steering/brake/handbrake axes, macro sequences, screen-reading, MapFinder integration,
anti-cheat evasion, non-Windows support.
