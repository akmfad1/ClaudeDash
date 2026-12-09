@echo off
rem Build dist\ClaudeDash (exe + files it reads + Chrome extension + guide) and dist\ClaudeDash.zip.
rem Needs: pip install pyinstaller pystray pillow
rem Files are copied one by one on purpose: bot.json and local.json hold secrets and must never be packaged.
setlocal
cd /d "%~dp0"
if exist dist\ClaudeDash rmdir /s /q dist\ClaudeDash || exit /b 1
if exist dist\ClaudeDash.zip del dist\ClaudeDash.zip
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name ClaudeDash ^
    --distpath dist\ClaudeDash --workpath build --specpath build app.py || exit /b 1
for %%f in (index.html pricing.json statusline.py bot.example.json START-HERE.html LICENSE) do copy /y %%f dist\ClaudeDash\ >nul || exit /b 1
xcopy /e /i /y extension dist\ClaudeDash\extension >nul || exit /b 1
python -m zipfile -c dist\ClaudeDash.zip dist\ClaudeDash || exit /b 1
echo Done: dist\ClaudeDash.zip
