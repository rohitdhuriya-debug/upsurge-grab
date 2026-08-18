@echo off
cd /d "%~dp0server"
rem without the venv, the pip below would quietly upgrade the system Python's
rem yt-dlp instead of the one the daemon actually runs
if not exist ".venv\Scripts\activate.bat" (
  echo No environment yet - run start.bat once first.
  pause
  exit /b 1
)
call .venv\Scripts\activate.bat
pip install --upgrade yt-dlp
echo.
echo yt-dlp updated. Sites change their players often - run this when a site stops working.
pause
