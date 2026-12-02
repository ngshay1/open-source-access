<#
.SYNOPSIS
    Set up Open Source Access to start automatically on Windows.

.DESCRIPTION
    Creates a Python virtual environment, installs dependencies, creates .env
    (if missing) and registers a Windows Scheduled Task that runs the app in the
    background with no console window. The app runs from this folder, and logs
    go to data\server.log.

    Default: the app starts when you sign in (personal AI PC). No admin rights needed.
    -AtStartup: the app starts when the PC boots, before anyone signs in
    (dedicated office machine). Needs an administrator PowerShell.

    Re-run the script after updating the code. It keeps .env and data\.

.PARAMETER AtStartup
    Start at boot instead of at sign-in. Runs as your account (without storing
    your password) and needs admin rights to set up.

.PARAMETER OpenFirewall
    Allow other PCs on private/domain networks to connect (needs admin). Only
    useful with HOST=0.0.0.0 in .env.

.PARAMETER WithOllama
    With -AtStartup: also start the Ollama model server at boot. (The Ollama app
    normally only starts when someone signs in.) Uses your account, so it finds
    the models you've already downloaded.

.PARAMETER HardwareProfile
    Hardware profile from deploy\profiles: default, small, medium, large or
    ai-workstation-300. Without this (and without -Runtime/-Access) the script
    asks, and recommends one for this PC.

.PARAMETER Runtime
    The program that runs the models: ollama, lmstudio, lemonade, or custom
    (with -BaseUrl).

.PARAMETER BaseUrl
    Server URL for -Runtime custom, e.g. http://gpu-box:8000/v1

.PARAMETER Access
    Who can use the app: this-pc (no login) or network (office network, with logins).

.PARAMETER Https
    on or off: encrypt connections. Recommended with -Access network; each PC then
    installs the app's certificate once (the login page shows how).

.PARAMETER Uninstall
    Remove the scheduled task and firewall rule. Keeps your files and data.

.PARAMETER Python
    Path to a specific python.exe (3.10+). By default the script uses the "py" launcher or "python".

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1

.EXAMPLE
    # Office server: run from an *administrator* PowerShell
    powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -AtStartup -WithOllama -OpenFirewall

.EXAMPLE
    # Corsair AI Workstation 300, shared with the office (administrator PowerShell)
    powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -HardwareProfile ai-workstation-300 -AtStartup -WithOllama -OpenFirewall

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$AtStartup,
    [switch]$OpenFirewall,
    [switch]$WithOllama,
    [string]$HardwareProfile = "",
    [ValidateSet("ollama", "lmstudio", "lemonade", "custom")][string]$Runtime = "",
    [string]$BaseUrl = "",
    [ValidateSet("this-pc", "network")][string]$Access = "",
    [ValidateSet("on", "off")][string]$Https = "",
    [switch]$Uninstall,
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$TaskName = "Open Source Access"
$RuleName = "Open Source Access"
$OllamaTaskName = "Ollama Server (Open Source Access)"
$AppDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$VenvPy = Join-Path $AppDir ".venv\Scripts\python.exe"
$VenvPyw = Join-Path $AppDir ".venv\Scripts\pythonw.exe"
$EnvFile = Join-Path $AppDir ".env"

function Say($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "Error: $msg" -ForegroundColor Red; exit 1 }

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$id).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-EnvSetting($name, $default) {
    if (Test-Path $EnvFile) {
        $line = Get-Content $EnvFile | Where-Object { $_ -match "^\s*$name\s*=" } | Select-Object -Last 1
        if ($line) {
            $value = ($line -split "=", 2)[1].Trim().Trim('"').Trim("'")
            if ($value) { return $value }
        }
    }
    return $default
}

function Remove-Task($name) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($task) {
        Say "Stopping the existing '$name' task"
        try {
            Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
        } catch {
            # e.g. a start-at-boot task, which was set up as administrator
            Fail "Couldn't remove the '$name' task: $($_.Exception.Message) Try again from an administrator PowerShell."
        }
        Start-Sleep -Seconds 2   # let the process exit so its files can be replaced
    }
}
function Stop-AppTask { Remove-Task $TaskName }

function Find-Ollama {
    $cmd = Get-Command "ollama.exe" -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $default = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $default) { return $default }
    return $null
}

function Find-Python {
    # Returns the command (as an array) for a working Python 3.10+.
    # Skips the Microsoft Store "python" placeholder, which isn't a real Python.
    $candidates = @()
    if ($Python) { $candidates += , @($Python) }
    $candidates += , @("py", "-3")
    $candidates += , @("python")
    foreach ($c in $candidates) {
        $exe = $c[0]
        $rest = @($c | Select-Object -Skip 1)
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        try {
            & $exe @rest -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { return , $c }
        } catch { }
    }
    return $null
}

# ---------------------------------------------------------------- uninstall
if ($Uninstall) {
    Stop-AppTask
    if (Get-ScheduledTask -TaskName $OllamaTaskName -ErrorAction SilentlyContinue) {
        if (Test-Admin) { Remove-Task $OllamaTaskName }
        else { Write-Warning "Re-run as administrator to also remove the '$OllamaTaskName' task." }
    }
    if (Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue) {
        if (Test-Admin) {
            Remove-NetFirewallRule -DisplayName $RuleName
            Say "Removed firewall rule '$RuleName'"
        } else {
            Write-Warning "A firewall rule '$RuleName' exists. Re-run as administrator to remove it."
        }
    }
    Say "Uninstalled. Your files and data are still in $AppDir"
    exit 0
}

# ---------------------------------------------------------------- checks
if (-not (Test-Path (Join-Path $AppDir "app\main.py"))) {
    Fail "Couldn't find the app. Run this script from the open-source-access folder."
}
if (($AtStartup -or $OpenFirewall) -and -not (Test-Admin)) {
    Fail "-AtStartup and -OpenFirewall need admin rights. Right-click PowerShell > 'Run as administrator' and try again."
}
if ($WithOllama -and -not $AtStartup) {
    Fail "-WithOllama only applies with -AtStartup. (When you sign in, the Ollama app already starts by itself.)"
}
$OllamaExe = $null
if ($WithOllama) {
    $OllamaExe = Find-Ollama
    if (-not $OllamaExe) { Fail "Ollama not found. Install it from https://ollama.com/download, then re-run." }
}
if ($HardwareProfile -and -not (Test-Path (Join-Path $AppDir "deploy\profiles\$HardwareProfile\app.env"))) {
    $names = (Get-ChildItem (Join-Path $AppDir "deploy\profiles") -Directory -ErrorAction SilentlyContinue).Name -join ", "
    Fail "Unknown hardware profile '$HardwareProfile'. Available: $names"
}
if ($Runtime -eq "custom" -and -not $BaseUrl) { Fail "-Runtime custom needs -BaseUrl." }
$py = Find-Python
if (-not $py) {
    Fail "Python 3.10+ not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then re-run."
}

# ---------------------------------------------------------------- install
Stop-AppTask   # before pip, so files in use can be upgraded

if (-not (Test-Path $VenvPy)) {
    Say "Creating Python virtual environment"
    $pyExe = $py[0]
    $pyArgs = @($py | Select-Object -Skip 1)
    & $pyExe @pyArgs -m venv (Join-Path $AppDir ".venv")
    if ($LASTEXITCODE -ne 0) { Fail "Creating the virtual environment failed." }
}

Say "Installing Python dependencies (this can take a minute)"
& $VenvPy -m pip install --quiet --upgrade pip
& $VenvPy -m pip install --quiet -r (Join-Path $AppDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { Fail "Installing dependencies failed (see the messages above)." }

if (-not (Test-Path $EnvFile)) {
    Say "Creating .env from .env.example (edit it to change settings)"
    Copy-Item (Join-Path $AppDir ".env.example") $EnvFile
}
New-Item -ItemType Directory -Force -Path (Join-Path $AppDir "data") | Out-Null

# ---------------------------------------------------------------- setup
# Hardware profile, runtime and who can connect. With options: applied without
# questions. Otherwise, in a console window, it asks (and recommends a profile).
$setupArgs = @()
if ($HardwareProfile) { $setupArgs += @("--profile", $HardwareProfile) }
if ($Runtime) { $setupArgs += @("--runtime", $Runtime) }
if ($BaseUrl) { $setupArgs += @("--base-url", $BaseUrl) }
if ($Access) { $setupArgs += @("--access", $Access) }
if ($Https) { $setupArgs += @("--https", $Https) }
$interactive = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
if ($setupArgs.Count -or $interactive) {
    if ($setupArgs.Count) { $setupArgs = @("--non-interactive") + $setupArgs } else { Say "Setup" }
    Push-Location $AppDir
    try { & $VenvPy -m app.cli setup @setupArgs --env-file $EnvFile } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { Fail "Setup failed (see above)." }
}

# ---------------------------------------------------------------- Ollama settings
# The profile's Ollama settings become user environment variables (Ollama reads
# them when it starts). Skipped when the app uses another runtime, or when the
# settings were customised and match no profile.
$OllamaSettings = [ordered]@{}
Push-Location $AppDir
try {
    $ollamaLines = @(& $VenvPy -m app.cli ollama-env --env-file $EnvFile)
    $ollamaRc = $LASTEXITCODE
} finally { Pop-Location }
if ($ollamaRc -eq 0) {
    foreach ($line in $ollamaLines) {
        if ($line -match '^([A-Z_][A-Z0-9_]*)=(.*)$') { $OllamaSettings[$Matches[1]] = $Matches[2] }
    }
    # Only ever remove settings this installer added earlier (listed in a marker
    # variable), never ones you set yourself.
    $MarkerVar = "OPEN_SOURCE_ACCESS_OLLAMA_SETTINGS"
    $managed = @(([Environment]::GetEnvironmentVariable($MarkerVar, "User") -split ",") | Where-Object { $_ })
    $ollamaChanged = $false
    foreach ($k in (@($OllamaSettings.Keys) + $managed | Select-Object -Unique)) {
        $want = $null
        if ($OllamaSettings.Contains($k)) { $want = $OllamaSettings[$k] }
        $have = [Environment]::GetEnvironmentVariable($k, "User")
        if ($have -ne $want) {
            [Environment]::SetEnvironmentVariable($k, $want, "User")   # $null removes it
            $ollamaChanged = $true
            if ($want) { Write-Host "    Ollama setting $k=$want" } else { Write-Host "    Removed Ollama setting $k" }
        }
        # Match this process too, so an Ollama started below sees the same settings.
        if ($want) { Set-Item -Path "Env:$k" -Value $want } else { Remove-Item -Path "Env:$k" -ErrorAction SilentlyContinue }
    }
    $markerValue = $null
    if ($OllamaSettings.Count) { $markerValue = @($OllamaSettings.Keys) -join "," }
    [Environment]::SetEnvironmentVariable($MarkerVar, $markerValue, "User")
    if ($ollamaChanged -and -not $WithOllama) {
        # The Ollama tray app reads these when it starts, so restart it if it's running.
        $tray = Get-Process -Name "ollama app" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($tray -and $tray.Path) {
            Say "Restarting Ollama so it uses the new settings"
            Stop-Process -Name "ollama app", "ollama" -Force -ErrorAction SilentlyContinue
            Start-Sleep -Seconds 2
            Start-Process -FilePath $tray.Path
        } else {
            Write-Host "    Start (or restart) Ollama for these settings to take effect."
        }
    }
}

$HostSetting = Get-EnvSetting "HOST" "127.0.0.1"
$Port = Get-EnvSetting "PORT" "8000"

# ---------------------------------------------------------------- scheduled task
# pythonw.exe = no console window. With no console, the app writes its log to
# data\server.log (or LOG_FILE from .env).
$action = New-ScheduledTaskAction -Execute $VenvPyw -Argument "-m app.main" -WorkingDirectory $AppDir
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name

if ($AtStartup) {
    # S4U: runs as you at boot without anyone signed in, and without storing your password.
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
    $when = "when this PC starts"
} else {
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $when = "when $user signs in"
}

if ($WithOllama) {
    Remove-Task $OllamaTaskName
    Say "Registering scheduled task '$OllamaTaskName' (starts $when)"
    if ($OllamaSettings.Count) {
        # Pass the profile's settings directly, so the boot-time server is tuned even
        # before anyone signs in. cmd /s strips only the outer quotes.
        $sets = ($OllamaSettings.Keys | ForEach-Object { "set `"$_=$($OllamaSettings[$_])`"" }) -join " & "
        $oAction = New-ScheduledTaskAction -Execute "cmd.exe" `
            -Argument "/d /s /c `"$sets & `"$OllamaExe`" serve`""
    } else {
        $oAction = New-ScheduledTaskAction -Execute $OllamaExe -Argument "serve"
    }
    Register-ScheduledTask -TaskName $OllamaTaskName -Action $oAction -Trigger $trigger `
        -Principal $principal -Settings $settings `
        -Description "Ollama model server for Open Source Access" | Out-Null
    Start-ScheduledTask -TaskName $OllamaTaskName
}

Say "Registering scheduled task '$TaskName' (starts $when)"
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings `
    -Description "Local AI chat server ($AppDir). Logs: data\server.log" | Out-Null
Start-ScheduledTask -TaskName $TaskName

# ---------------------------------------------------------------- firewall
if ($OpenFirewall) {
    if (Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue) {
        Remove-NetFirewallRule -DisplayName $RuleName
    }
    New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Action Allow `
        -Protocol TCP -LocalPort $Port -Profile Private, Domain | Out-Null
    Say "Firewall: allowed TCP port $Port on private and domain networks (not public Wi-Fi)"
}

# ---------------------------------------------------------------- verify
# wait-ready reads .env, so it uses HTTPS and trusts this install's own certificate when on.
Say "Waiting for the app to respond"
Push-Location $AppDir
try { & $VenvPy -m app.cli wait-ready --timeout 30 } finally { Pop-Location }
$ok = ($LASTEXITCODE -eq 0)
$log = Get-EnvSetting "LOG_FILE" (Join-Path $AppDir "data\server.log")
if (-not $ok) {
    Fail "The app didn't start. Check the log: $log"
}

Say "Open Source Access is running and will start automatically $when."
Write-Host ""
$scheme = "http"
if ((Get-EnvSetting "HTTPS" "off") -in @("on", "true", "1", "yes")) { $scheme = "https" }
Write-Host "  Open:      ${scheme}://127.0.0.1:$Port"
if ($HostSetting -eq "0.0.0.0") {
    $ip = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
           Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
           Select-Object -First 1).IPAddress
    if (-not $ip) { $ip = "<this-pc-ip>" }
    Write-Host "  Network:   ${scheme}://${ip}:$Port"
    if ($scheme -eq "https") {
        Write-Host "  Each PC:   install ${scheme}://${ip}:$Port/ca.crt once (the login page shows how)"
    } else {
        Write-Host "  Note:      logins cross the network unencrypted. Re-run with -Https on to encrypt them."
    }
    if (-not $OpenFirewall) {
        Write-Host "  Firewall:  other PCs may be blocked. Re-run as admin with -OpenFirewall to allow them."
    }
}
Write-Host "  Settings:  notepad `"$EnvFile`"   then re-run this script to restart"
Write-Host "  Logs:      $log"
Write-Host "  Stop/start: Task Scheduler > '$TaskName', or: Stop-ScheduledTask '$TaskName' / Start-ScheduledTask '$TaskName'"
Write-Host "  Add user:  .venv\Scripts\python -m app.cli create-user <name> [--admin]   (from $AppDir)"
Write-Host "  Check:     .venv\Scripts\python -m app.cli doctor   (from $AppDir)"
Write-Host "  Change setup (profile, runtime, who can connect): run this installer again"
