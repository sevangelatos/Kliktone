@echo off
rem Portable windowed launcher for Shutterbox.
rem Self-locates via %~dp0, so the project folder can be moved or renamed
rem and double-clicking this file keeps working. The app itself runs under
rem pythonw.exe (no console window); this launcher console closes at once.
rem
rem First run (no .venv yet): uv builds the environment, then the app starts.
rem The folder argument is re-quoted so paths containing spaces survive;
rem only the first argument is used, matching the app.
cd /d "%~dp0"
set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYW%" (
    echo Shutterbox: first run - building the Python environment with uv...
    uv sync
)
if not exist "%PYW%" (
    echo Shutterbox: could not create .venv - is uv installed and on PATH?
    pause
    exit /b 1
)
if "%~1"=="" (
    start "" "%PYW%" -m shutterbox
) else (
    start "" "%PYW%" -m shutterbox "%~1"
)