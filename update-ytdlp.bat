@echo off
cd /d "%~dp0server"
call .venv\Scripts\activate.bat
pip install --upgrade yt-dlp
echo.
echo yt-dlp updated. Sites change their players often - run this when a site stops working.
pause
