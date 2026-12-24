@echo off
rem Portable windowed launcher for Shutterbox.
rem Self-locates via %~dp0, so the project folder can be moved or renamed
rem and double-clicking this file keeps working. The app itself runs under
rem pythonw.exe (no console window); this launcher console closes at once.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" -m shutterbox %*
