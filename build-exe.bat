@echo off
chcp 65001 >nul
REM ============================================================
REM  video-analyzer - build a standalone Windows exe (PyInstaller)
REM
REM  Bundles Python + deps + the video-analyzer code + ffmpeg/ffprobe
REM  into a single dist\video-analyzer.exe. The target machine needs
REM  NO Python and NO ffmpeg install: the exe's frozen bootstrap puts
REM  the bundled ffmpeg on PATH at runtime and writes its data/config
REM  to %APPDATA%\capcut-mcp\ (uploads, clips, analysis reports).
REM
REM  Prereqs:
REM    1) venv with project deps:
REM         python -m venv .venv
REM         .venv\Scripts\pip install -r requirements.txt
REM    2) PyInstaller:  .venv\Scripts\pip install pyinstaller
REM    3) ffmpeg.exe + ffprobe.exe somewhere; set FFMPEG_BIN below.
REM
REM  Usage:  build-exe.bat   ->   dist\video-analyzer.exe
REM ============================================================
setlocal
set "PROJECT_DIR=%~dp0"

REM >>> Adjust to the directory containing ffmpeg.exe + ffprobe.exe
set "FFMPEG_BIN=C:\ffmpeg\bin"

cd /d "%PROJECT_DIR%"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Run first:
    echo         python -m venv .venv
    echo         .venv\Scripts\pip install -r requirements.txt pyinstaller
    exit /b 1
)
if not exist "%FFMPEG_BIN%\ffmpeg.exe" (
    echo [ERROR] ffmpeg.exe not found in "%FFMPEG_BIN%".
    echo         Set FFMPEG_BIN at the top of this script to your ffmpeg bin dir.
    exit /b 1
)
if not exist "%FFMPEG_BIN%\ffprobe.exe" (
    echo [ERROR] ffprobe.exe not found in "%FFMPEG_BIN%".
    exit /b 1
)

echo [1/2] PyInstaller: building onefile exe with bundled ffmpeg...
REM  - --collect-all mcp.server : FastMCP/stdio (NOT --collect-all mcp, which
REM    would try to import mcp.cli -> optional 'typer' dep -> collection fails)
REM  - jianying_template.json is the no-donor draft skeleton (data file)
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --onefile --name video-analyzer ^
  --add-data "mcp_server/jianying_template.json;mcp_server" ^
  --add-binary "%FFMPEG_BIN%\ffmpeg.exe;ffmpeg" ^
  --add-binary "%FFMPEG_BIN%\ffprobe.exe;ffmpeg" ^
  --collect-all mcp.server --collect-all openai --collect-all pydantic ^
  frozen_entry.py
if errorlevel 1 (
    echo [ERROR] PyInstaller build failed. See output above.
    exit /b 1
)

echo [2/2] Done: dist\video-analyzer.exe
echo       Point an MCP client at this exe (command = full path to the exe).
echo       Data/config land in %APPDATA%\capcut-mcp\ on first run.
endlocal