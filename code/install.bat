@echo off
chcp 65001 >nul
echo ========================================
echo    KidBookAI - Install Script
echo ========================================
echo.
echo [1/3] Checking Python...
python --version
if errorlevel 1 (
    echo [ERROR] Python not found
    pause
    exit /b 1
)
echo [OK] Python available
echo.
echo [2/3] Installing dependencies...
conda run -p "D:\KidBookAI\envs\KidBookAI" pip install flask openai dashscope pillow reportlab requests xmltodict
echo.
echo ========================================
echo [OK] Install done!
echo ========================================
echo.
echo Next:
echo   python generate_book.py
echo.
pause
