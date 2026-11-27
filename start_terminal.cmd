@echo off
rem MCP Terminal: secured local launcher. Existing private state stays in place.
setlocal
cd /d "%~dp0"
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
"%PY%" -I -B "%~dp0terminal_launcher.py" %*
if errorlevel 1 pause
