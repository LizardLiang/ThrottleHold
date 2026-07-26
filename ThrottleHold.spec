# PyInstaller build spec for ThrottleHold.
#
# Build with:  pyinstaller ThrottleHold.spec --noconfirm
# or just run: .\build.ps1
#
# Three things here are load-bearing and easy to get wrong:
#
# 1. `collect_all("vgamepad")` -- vgamepad ships ViGEmClient.dll as package
#    *data*, not as a Python extension module. PyInstaller's dependency
#    analysis walks imports, so without this the exe builds cleanly and
#    then fails at runtime with the virtual-gamepad backend permanently
#    "unavailable" -- i.e. the primary backend silently missing from an
#    otherwise working app. This must be built in an environment where
#    vgamepad is actually installed, or the DLL cannot be collected.
#
# 2. config.toml is bundled as a data file and resolved at runtime by
#    throttlehold.config.default_config_path(), which branches on
#    sys.frozen. The app refuses to start without it.
#
# 3. `collect_all("rapidocr")` carries the OCR model files used by farming
#    mode. Static import analysis alone does not include those model assets.

import os

from PyInstaller.utils.hooks import collect_all

vgamepad_datas, vgamepad_binaries, vgamepad_hiddenimports = collect_all("vgamepad")
rapidocr_datas, rapidocr_binaries, rapidocr_hiddenimports = collect_all("rapidocr")

a = Analysis(
    ["src/throttlehold/__main__.py"],
    pathex=["src"],
    binaries=[*vgamepad_binaries, *rapidocr_binaries],
    datas=[("config.toml", "."), *vgamepad_datas, *rapidocr_datas],
    hiddenimports=[
        # pynput resolves its platform backend dynamically at import
        # time, so the Windows implementations are invisible to static
        # analysis. Missing these breaks the panic hotkey and the
        # physical-input guard -- both safety features.
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        "win32gui",
        "win32process",
        *vgamepad_hiddenimports,
        *rapidocr_hiddenimports,
    ],
    hookspath=[],
    runtime_hooks=[],
    # Trim the bundle, but ONLY packages this app never touches.
    #
    # Do NOT add PySide6.* submodules here. An earlier version of this
    # spec excluded QtNetwork/QtQml/QtSql/etc. to shave ~15MB; the exe
    # built cleanly and then died at startup with
    #   ImportError: DLL load failed while importing QtWidgets:
    #   The specified procedure could not be found.  (ERROR_PROC_NOT_FOUND)
    # PyInstaller's PySide6 hook collects Qt's DLLs, plugins, and binding
    # modules as one interdependent set; excluding a submodule leaves the
    # remaining binaries expecting exports that are no longer there. The
    # size saving is not worth an exe that cannot start.
    excludes=[
        "tkinter",
        "matplotlib",
        "scipy",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="ThrottleHold",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    # GUI app: no console window. Set THROTTLEHOLD_CONSOLE=1 to build a
    # console variant instead, which is what the smoke test in build.ps1
    # uses -- a windowed build reports startup failures as a modal dialog
    # that no automated check can read (and that pops up on the user's
    # screen), whereas the console variant writes the traceback to stderr.
    console=os.environ.get("THROTTLEHOLD_CONSOLE") == "1",
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
