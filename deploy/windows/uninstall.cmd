@echo off
rem Double-click to stop Open Source Access from starting automatically.
rem Your settings (.env) and data (users, chats, documents) are kept.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -Uninstall
pause
