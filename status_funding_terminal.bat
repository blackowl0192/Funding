@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=.venv\Scripts\python.exe"

call scripts\check_venv.cmd
if errorlevel 1 (
    pause
    exit /b 1
)

"%PYTHON_EXE%" scripts\runtime_manager.py status

if errorlevel 1 (
    echo.
    echo Operation failed.
    pause
    exit /b 1
)

ping -n 3 127.0.0.1 >nul
exit /b 0
