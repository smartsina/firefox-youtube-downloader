@echo off
cd /d "%~dp0"

if not exist ".venv" (
    echo Creating virtual environment and installing requirements...
    python -m venv .venv
    if errorlevel 1 (
        echo Python not found! Please install Python 3.10+ from python.org and check "Add Python to PATH".
        pause
        exit /b 1
    )
    .venv\Scripts\pip install -r requirements.txt
)

.venv\Scripts\python app.py
pause
