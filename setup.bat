@echo off
chcp 65001 >nul
REM ============================================================
REM Video AI Analyzer - Windows 安装脚本
REM ============================================================

set SCRIPT_DIR=%~dp0
echo ============================================
echo   Video AI Analyzer - Windows 安装
echo ============================================
echo.

REM ---------- 1. 检查 Python ----------
echo [1/4] 检查 Python...
where python >nul 2>&1
if %errorlevel% neq 0 (
    echo   ❌ 未找到 Python，请从 https://www.python.org 下载安装
    echo   安装时务必勾选 "Add Python to PATH"
    pause
    exit /b 1
)
python --version
echo   ✅ Python 已就绪

REM ---------- 2. 检查 ffmpeg ----------
echo.
echo [2/4] 检查 ffmpeg...
where ffmpeg >nul 2>&1
if %errorlevel% neq 0 (
    echo   ⚠️  ffmpeg 未安装
    echo   请从 https://ffmpeg.org/download.html 下载
    echo   解压后将 bin 目录添加到系统 PATH 环境变量
    echo.
    echo   或使用 winget 安装: winget install ffmpeg
    echo.
    choice /c yn /m "跳过继续？(Y=是 N=退出)"
    if errorlevel 2 exit /b 1
) else (
    ffmpeg -version 2>&1 | findstr "ffmpeg version"
    echo   ✅ ffmpeg 已就绪
)

REM ---------- 3. 创建 venv 并安装依赖 ----------
echo.
echo [3/4] 创建虚拟环境并安装依赖...
cd /d "%SCRIPT_DIR%"
python -m venv venv
call venv\Scripts\activate.bat
pip install --upgrade pip -q
pip install -r requirements.txt -q
echo   ✅ 依赖安装完成

REM ---------- 4. 创建目录 ----------
echo.
echo [4/4] 创建数据目录...
if not exist data\uploads mkdir data\uploads
echo   ✅ data\uploads\

echo.
echo ============================================
echo   安装完成！
echo.
echo   启动服务（前台运行）:
echo     cd /d "%SCRIPT_DIR%"
echo     venv\Scripts\activate.bat
echo     uvicorn backend.main:app --host 0.0.0.0 --port 5000
echo.
echo   或双击运行: start-server.bat
echo.
echo   浏览器: http://localhost:5000
echo.
echo   注意：请确保 LM Studio 已启动并加载了视觉模型
echo ============================================
pause
