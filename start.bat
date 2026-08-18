@echo off
title Upsurge Grab
cd /d "%~dp0server"
if not exist ".venv" (
  echo Creating the environment, one moment...
  python -m venv .venv
  call .venv\Scripts\activate.bat
  python -m pip install --upgrade pip -q
  pip install -r requirements.txt
) else (
  call .venv\Scripts\activate.bat
)
echo.
python main.py
pause
