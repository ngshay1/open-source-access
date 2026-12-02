@echo off
rem Double-click to set up Open Source Access to start when you sign in.
rem For an office server (start at boot), run install.ps1 from an admin PowerShell instead:
rem   powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -AtStartup -WithOllama -OpenFirewall
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
pause
