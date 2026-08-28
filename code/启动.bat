@echo off
REM ============================================================
REM   Children Picture Book Generator - One-click Launcher
REM   Double-click this file to start the web server
REM ============================================================

chcp 65001 > nul

echo.
echo ============================================================
echo   Children Picture Book Generator - Starting
echo ============================================================
echo.

REM Jump to the directory where this bat file is located
cd /d "%~dp0"

REM Use python.exe in the virtual environment directly (no activate needed)
set PYTHON_PATH=%~dp0..\envs\KidBookAI\python.exe

echo [1/3] Checking Python environment...
if not exist "%PYTHON_PATH%" (
    echo.
    echo [ERROR] python.exe not found: %PYTHON_PATH%
    echo   Please confirm that conda environment KidBookAI is installed
    echo.
    pause
    exit /b 1
)
echo   OK: %PYTHON_PATH%

set INTERNAL_WEB_TOKEN=kidbookai-internal
if exist "%~dp0.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if "%%A"=="INTERNAL_WEB_TOKEN" if not "%%B"=="" set INTERNAL_WEB_TOKEN=%%B
    )
)

REM Open the browser (wait 3 seconds to ensure Flask starts)
echo.
echo [2/3] Opening browser (will wait 3 seconds)...
start "" cmd /c "timeout /t 3 > nul & start http://127.0.0.1:5001/?token=%INTERNAL_WEB_TOKEN%"

REM Start Flask server
echo.
echo [3/3] Starting web server...
echo.
echo ============================================================
echo   Access: http://127.0.0.1:5001/
echo   (If the browser does not open automatically, please visit manually)
echo   Press Ctrl+C to stop
echo ============================================================
echo.

"%PYTHON_PATH%" backend\app.py

echo.
echo The service has stopped.
pause
