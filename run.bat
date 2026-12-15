@echo off
cd /d "%~dp0"
where python >nul 2>nul || (echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add Python to PATH". & pause & exit /b)
if not exist venv ( python -m venv venv )
call venv\Scripts\activate.bat
pip install -r requirements.txt
start "" http://127.0.0.1:5000
python app.py
pause
