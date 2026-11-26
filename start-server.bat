@echo off
chcp 65001 >nul
cd /d "%~dp0"
call venv\Scripts\activate.bat
echo ============================================
echo   Video AI Analyzer
echo   http://localhost:5000
echo   按 Ctrl+C 停止
echo ============================================
uvicorn backend.main:app --host 0.0.0.0 --port 5000
pause
