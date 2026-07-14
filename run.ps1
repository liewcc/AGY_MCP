$root    = Split-Path -Parent $MyInvocation.MyCommand.Path
$nodeDir = Join-Path $root ".node_venv"
$tuiDir  = Join-Path $root "tui"

$lockFile = Join-Path $tuiDir ".tui.lock"

if (Test-Path $lockFile) {
    $existingPid = (Get-Content $lockFile -Raw -ErrorAction SilentlyContinue)
    if ($existingPid) { $existingPid = $existingPid.Trim() }
    if ($existingPid -match '^\d+$' -and (Get-Process -Id $existingPid -ErrorAction SilentlyContinue)) {
        Write-Error "TUI appears to already be running (PID $existingPid). Close that window before starting a new one."
        Read-Host "Press Enter to exit"; exit 1
    }
    # Stale lock from a previous session that didn't exit cleanly — clean it up and proceed.
    Remove-Item $lockFile -Force -ErrorAction SilentlyContinue
}
Set-Content -Path $lockFile -Value $PID -NoNewline

if (-not (Test-Path "$nodeDir\node.exe")) {
    Write-Error "Portable Node.js not found in .node_venv. Run setup.bat first."
    Remove-Item $lockFile -Force -ErrorAction SilentlyContinue
    Read-Host "Press Enter to exit"; exit 1
}

$cfgPath = Join-Path $root "service_config.json"
$port = 18901
if (Test-Path $cfgPath) {
    try {
        $cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json
        if ($cfg.port -ne $null) { $port = [int]$cfg.port }
    } catch {}
}

# Ensure agy_service.py is running on the configured port; start it if not.
function Test-Service {
    try { Invoke-WebRequest -Uri "http://127.0.0.1:$port/health" -UseBasicParsing -TimeoutSec 2 | Out-Null; return $true }
    catch { return $false }
}

# Bare `python` / `py` resolve to the Microsoft Store App Execution Alias, which
# runs under filesystem virtualization and CANNOT see %LOCALAPPDATA%\agy\bin\agy.exe.
# Prefer the python.org Install Manager shim; fall back to bare python.
$py = Join-Path $env:LOCALAPPDATA "Python\bin\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
$pyw = if ($py -like "*python.exe") { $py -replace 'python\.exe$', 'pythonw.exe' } else { $py }

if (Test-Service) {
    Write-Host "agy_service already running on :$port." -ForegroundColor Green
} else {
    Write-Host "agy_service offline - starting it..." -ForegroundColor Yellow
    $logOut = Join-Path $root "service_stdout.log"
    $logErr = Join-Path $root "service_stderr.log"
    Start-Process -FilePath $pyw -ArgumentList "agy_service.py" -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $logOut -RedirectStandardError $logErr | Out-Null
    Write-Host "  Waiting for service to come up..." -ForegroundColor Yellow
    $ready = $false
    foreach ($i in 1..20) {
        Start-Sleep -Milliseconds 500
        if (Test-Service) { $ready = $true; break }
    }
    if ($ready) { Write-Host "  Service is up." -ForegroundColor Green }
    else { Write-Warning "  Service did not respond in time - see service_stderr.log." }
}

$env:PATH = "$nodeDir;" + $env:PATH
Set-Location $tuiDir

Write-Host "Building TUI..." -ForegroundColor Yellow
& "$nodeDir\node.exe" build.mjs
if ($LASTEXITCODE -ne 0) { Write-Error "Build failed"; Remove-Item $lockFile -Force -ErrorAction SilentlyContinue; Read-Host; exit 1 }

Write-Host "Starting TUI..." -ForegroundColor Green
& "$nodeDir\node.exe" "dist\app.mjs"

Remove-Item $lockFile -Force -ErrorAction SilentlyContinue
