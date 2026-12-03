# CI: exercise deploy/windows/install.ps1 end to end on GitHub's Windows runners (as administrator).
# Run from the repository root.
$ErrorActionPreference = "Stop"
function Step($msg) { Write-Host "`n===== $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "FAILED: $msg" -ForegroundColor Red; exit 1 }
function Installer([string[]]$installerArgs) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\install.ps1 @installerArgs
    if ($LASTEXITCODE -ne 0) { Fail "install.ps1 $($installerArgs -join ' ') exited $LASTEXITCODE" }
}
function Healthy($url) {
    try { return (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 $url).Content } catch { return $null }
}

Step "Stand-in model server on :11434"
python -m pip install -q fastapi uvicorn
$fake = Start-Process python -ArgumentList "tests\ci\fake_model_server.py", "11434" -PassThru -WindowStyle Hidden
for ($i = 0; $i -lt 30 -and -not (Healthy "http://127.0.0.1:11434/v1/models"); $i++) { Start-Sleep 1 }

Step "Install (start at boot, as the CI user)"
Installer @("-HardwareProfile", "default", "-Runtime", "ollama", "-Access", "this-pc", "-AtStartup")
foreach ($t in @("Open Source Access", "Open Source Access Backup")) {
    if (-not (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue)) { Fail "task '$t' missing" }
}
$h = Healthy "http://127.0.0.1:8000/api/health"
if ($h -notmatch '"model_server":true') { Fail "health: $h" }
if (-not (Test-Path "data\server.log")) { Fail "no data\server.log (background logging)" }

Step "doctor"
& .venv\Scripts\python -m app.cli doctor
if ($LASTEXITCODE -ne 0) { Fail "doctor reported problems" }

Step "Backup task, run now"
Start-ScheduledTask -TaskName "Open Source Access Backup"
for ($i = 0; $i -lt 60 -and -not (Get-ChildItem data\backups\osa-backup-*.zip -ErrorAction SilentlyContinue); $i++) { Start-Sleep 1 }
$backup = Get-ChildItem data\backups\osa-backup-*.zip -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1
if (-not $backup) { Fail "backup task wrote nothing" }

Step "Restore"
Installer @("-Restore", $backup.FullName)
if (-not (Healthy "http://127.0.0.1:8000/api/health")) { Fail "not running after restore" }

Step "Re-run (upgrade path) keeps the setup and asks nothing"
Installer @()
if (-not (Healthy "http://127.0.0.1:8000/api/health")) { Fail "not running after re-run" }
if ((Get-ScheduledTask -TaskName "Open Source Access").Principal.LogonType -ne "S4U") { Fail "start mode changed" }

Step "Backups off is remembered"
Installer @("-Backups", "off")
if (Get-ScheduledTask -TaskName "Open Source Access Backup" -ErrorAction SilentlyContinue) { Fail "backup task still there" }

Step "Uninstall"
Installer @("-Uninstall")
if (Get-ScheduledTask -TaskName "Open Source Access" -ErrorAction SilentlyContinue) { Fail "task left behind" }
Stop-Process -Id $fake.Id -ErrorAction SilentlyContinue
Write-Host "Windows installer: all checks passed"
