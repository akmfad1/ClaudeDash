@echo off
rem Start ClaudeDash and open it in the default browser
cd /d "%~dp0"
python server.py --open %*
