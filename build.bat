@echo off
setlocal

cd /d "%~dp0"

echo Building app...
python build.py

if errorlevel 1 (
    echo Build failed.
    pause
    exit /b 1
)

echo.
echo Build complete:
echo %~dp0dist\照片按拍摄日期整理工具.exe
pause
