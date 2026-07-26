# Build ThrottleHold.exe.
#
# Usage:  .\build.ps1
#
# Run this from inside the venv that has the runtime dependencies
# installed (pip install -e ".[dev]"). The vgamepad check below is not
# a formality: PyInstaller can only bundle ViGEmClient.dll if vgamepad
# is importable at build time, and a build without it produces an exe
# whose primary backend is permanently unavailable -- an app that looks
# fine until you try to use it.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# NOTE: do not blanket-kill ThrottleHold processes here. The user runs this
# app; a build must never terminate a running instance. If dist\ThrottleHold.exe
# is locked, report it and stop -- the person at the keyboard decides whether to
# close their app, not the build script.

Write-Host "== Checking build dependencies ==" -ForegroundColor Cyan

$missing = @()
foreach ($mod in @(
    "PySide6",
    "vgamepad",
    "pynput",
    "win32gui",
    "PIL",
    "numpy",
    "rapidocr",
    "onnxruntime",
    "PyInstaller"
)) {
    python -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('$mod') else 1)" 2>$null
    if ($LASTEXITCODE -ne 0) { $missing += $mod }
}

if ($missing.Count -gt 0) {
    Write-Host "Missing: $($missing -join ', ')" -ForegroundColor Red
    if ($missing -contains "vgamepad") {
        Write-Host ""
        Write-Host "vgamepad is required AT BUILD TIME so ViGEmClient.dll can be" -ForegroundColor Yellow
        Write-Host "bundled. Building without it yields an exe where the virtual" -ForegroundColor Yellow
        Write-Host "gamepad backend reports 'unavailable' forever." -ForegroundColor Yellow
        Write-Host ""
        Write-Host "Installing vgamepad also installs the ViGEmBus driver and will" -ForegroundColor Yellow
        Write-Host "raise a UAC prompt. That driver is needed to run the app at all." -ForegroundColor Yellow
    }
    if (($missing -contains "rapidocr") -or ($missing -contains "onnxruntime")) {
        Write-Host ""
        Write-Host "rapidocr and onnxruntime are required for screen-aware farming." -ForegroundColor Yellow
        Write-Host "Their OCR models must be present when PyInstaller builds the exe." -ForegroundColor Yellow
    }
    Write-Host ""
    Write-Host "Fix:  pip install -e `".[dev]`" ; pip install pyinstaller" -ForegroundColor Green
    exit 1
}

Write-Host "All build dependencies present." -ForegroundColor Green
Write-Host ""
Write-Host "== Running test suite ==" -ForegroundColor Cyan
python -m pytest -q
if ($LASTEXITCODE -ne 0) {
    Write-Host "Tests failed - refusing to build." -ForegroundColor Red
    exit 1
}

# Build a CONSOLE variant first and actually launch it. A PyInstaller
# build can succeed and still produce an exe that dies instantly on a
# missing DLL or a bad Qt API call -- neither the test suite nor the
# build log catches that, because the tests never instantiate the GUI.
# The windowed build reports such failures as a modal dialog, which no
# script can read, so the smoke test uses the console variant and reads
# stderr. QT_QPA_PLATFORM=offscreen keeps a window off the user's screen.
Write-Host ""
Write-Host "== Smoke test: building console variant ==" -ForegroundColor Cyan
$env:THROTTLEHOLD_CONSOLE = "1"
pyinstaller ThrottleHold.spec --noconfirm --clean
$buildExit = $LASTEXITCODE
Remove-Item Env:\THROTTLEHOLD_CONSOLE -ErrorAction SilentlyContinue
if ($buildExit -ne 0) {
    Write-Host "Console build failed." -ForegroundColor Red
    exit 1
}

Write-Host "== Smoke test: launching exe ==" -ForegroundColor Cyan
$exePath = Join-Path $PSScriptRoot "dist\ThrottleHold.exe"
$env:QT_QPA_PLATFORM = "offscreen"
$smokeErr = Join-Path $env:TEMP "throttlehold_smoke_err.txt"
$proc = Start-Process -FilePath ".\dist\ThrottleHold.exe" -PassThru -NoNewWindow `
    -RedirectStandardOutput (Join-Path $env:TEMP "throttlehold_smoke_out.txt") `
    -RedirectStandardError $smokeErr
$exitedEarly = $proc.WaitForExit(20000)
Remove-Item Env:\QT_QPA_PLATFORM -ErrorAction SilentlyContinue

if ($exitedEarly) {
    Write-Host "SMOKE TEST FAILED - exe exited with code $($proc.ExitCode)" -ForegroundColor Red
    Write-Host "--- stderr ---" -ForegroundColor Red
    Get-Content $smokeErr -ErrorAction SilentlyContinue
    Write-Host "Refusing to produce a windowed build that cannot start." -ForegroundColor Red
    exit 1
}
# A onefile exe is TWO processes: the bootloader parent unpacks to a
# temp dir and spawns the real app as a child. Killing only $proc leaves
# the child alive holding an open handle on dist\ThrottleHold.exe, and
# the next PyInstaller run then dies with "access denied" trying to
# replace it. Kill the whole family by name, then wait for the lock to
# actually clear before continuing.
$proc.Kill()
$proc.WaitForExit(5000) | Out-Null
Get-Process -Name "ThrottleHold" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

$locked = $true
foreach ($attempt in 1..20) {
    try {
        $fs = [System.IO.File]::Open($exePath, 'Open', 'ReadWrite', 'None')
        $fs.Close()
        $locked = $false
        break
    } catch {
        Start-Sleep -Milliseconds 500
    }
}
if ($locked) {
    Write-Host "Smoke-test process still holds a lock on the exe after 10s." -ForegroundColor Red
    Write-Host "Close any running ThrottleHold.exe and re-run." -ForegroundColor Red
    exit 1
}
Write-Host "Smoke test passed: exe started and stayed running." -ForegroundColor Green

Write-Host ""
Write-Host "== Building ThrottleHold.exe (windowed) ==" -ForegroundColor Cyan
pyinstaller ThrottleHold.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) {
    Write-Host "Build failed." -ForegroundColor Red
    exit 1
}

$exe = Join-Path $PSScriptRoot "dist\ThrottleHold.exe"
if (-not (Test-Path $exe)) {
    Write-Host "Build reported success but $exe is missing." -ForegroundColor Red
    exit 1
}

$sizeMb = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Write-Host ""
Write-Host "Built: $exe ($sizeMb MB)" -ForegroundColor Green
Write-Host ""
Write-Host "Before trusting it, bench-verify: launch the exe, confirm the" -ForegroundColor Cyan
Write-Host "backend dropdown reads 'ready' (NOT 'ViGEmBus not installed')," -ForegroundColor Cyan
Write-Host "then hold 60% and watch the Z axis move in joy.cpl." -ForegroundColor Cyan
