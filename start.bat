@echo off
cd /d "%~dp0"
where ffmpeg >nul 2>nul || (echo Install FFmpeg and add it to PATH & pause & exit /b 1)
python -m pip install -r requirements.txt || (pause & exit /b 1)
python app.py %*
pause
