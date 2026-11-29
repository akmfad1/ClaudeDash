@echo off
rem Start ClaudeDash (dashboard + Telegram bot + tray icon) and open the dashboard
cd /d "%~dp0"
start "" pythonw app.py --open %*
