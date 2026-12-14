@echo off
setlocal
cd /d "%~dp0"

rem Rebuilds .venv with Python 3.14. Does not touch PostgreSQL, .env or migrations.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\repair_venv.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
    echo Done. Now start funding_terminal.bat
) else (
    echo repair_venv FAILED. See the messages above.
)
pause
exit /b %RC%
