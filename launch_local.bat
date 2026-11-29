@echo off
title Sweet Box Local Server
cd /d "%~dp0"

echo [1/4] Checking local MySQL service...
net start MySQL80 >nul 2>&1

echo [2/4] Activating Python virtual environment...
call ".\venv\Scripts\activate.bat"

echo [3/4] Applying any pending migrations...
python manage.py migrate --noinput

echo [4/4] Opening browser and starting Sweet Box on http://127.0.0.1:8000/login/ ...
start "" "http://127.0.0.1:8000/login/"
python manage.py runserver 0.0.0.0:8000
pause