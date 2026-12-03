
@echo off
title LiveCaptions
cd /d "%~dp0"

set GOOGLE_GENAI_API_VERSION=v1beta

echo Starting LiveCaptions...
echo.

if not exist ".venv\Scripts\python.exe" (
    echo ERROR: Python not found!
    pause
    exit /b 1
)

if not exist "captions.py" (
    echo ERROR: captions.py not found!
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -u "captions.py"

echo.
echo Program finished. Exit code: %ERRORLEVEL%
echo.
pause
