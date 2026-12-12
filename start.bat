@echo off
rem Start AI Code Dash (dashboard + Telegram bot + tray icon) and open the dashboard
cd /d "%~dp0"
start "" pythonw app.py --open %*
