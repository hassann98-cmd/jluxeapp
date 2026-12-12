@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv
    ".venv\Scripts\pip.exe" install --upgrade pip
    ".venv\Scripts\pip.exe" install -r requirements.txt
)
".venv\Scripts\pip.exe" install pyinstaller
".venv\Scripts\pyinstaller.exe" --noconfirm --onefile --name "MahakWooConnector" --add-data "templates;templates" app.py
echo.
echo Done! Standalone EXE created at: dist\MahakWooConnector.exe
pause
