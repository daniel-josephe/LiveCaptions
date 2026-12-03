
@echo off
title LiveCaptions
cd /d "%~dp0"

set "PATH=%WINDIR%\System32;%PATH%"
set GOOGLE_GENAI_API_VERSION=v1beta

echo ========================================
echo             LiveCaptions
echo ========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo ERROR: Python is not installed or not added to PATH.
    echo Install Python 3.11 and enable Add Python to PATH.
    pause
    exit /b 1
)

if not exist "captions.py" (
    echo ERROR: captions.py not found!
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo ERROR: Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo Installing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt

if errorlevel 1 (
    echo ERROR: Failed to install dependencies.
    pause
    exit /b 1
)

echo.
echo Starting LiveCaptions...
echo.

".venv\Scripts\python.exe" -u "captions.py"

echo.
echo Program finished. Exit code: %ERRORLEVEL%
pause
