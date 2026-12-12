@echo off
rem Build dist\AICodeDash (exe + files it reads + Chrome extension + guide) and dist\AICodeDash.zip.
rem Needs: pip install pyinstaller pystray pillow
rem Files are copied one by one on purpose: bot.json and local.json hold secrets and must never be packaged.
setlocal
cd /d "%~dp0"
if exist dist\AICodeDash rmdir /s /q dist\AICodeDash || exit /b 1
if exist dist\AICodeDash.zip del dist\AICodeDash.zip
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name AICodeDash --icon "%cd%\icon.ico" ^
    --distpath dist\AICodeDash --workpath build --specpath build app.py || exit /b 1
for %%f in (index.html icon.ico pricing.json statusline.py bot.example.json START-HERE.html LICENSE) do copy /y %%f dist\AICodeDash\ >nul || exit /b 1
xcopy /e /i /y extension dist\AICodeDash\extension >nul || exit /b 1
python -m zipfile -c dist\AICodeDash.zip dist\AICodeDash || exit /b 1
echo Done: dist\AICodeDash.zip
