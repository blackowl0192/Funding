@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=.venv\Scripts\python.exe"
set "APP_URL=http://127.0.0.1:8000"

:menu
cls
echo =================================
echo Funding Arbitrage Terminal
echo =================================
echo 1. Start
echo 2. Stop
echo 3. Restart
echo 4. Status
echo 5. Open Browser
echo 6. View Log
echo 7. Check environment
echo 0. Exit
echo.
set "choice="
set /p choice=Select option: 

if "%choice%"=="1" goto start_app
if "%choice%"=="2" goto stop_app
if "%choice%"=="3" goto restart_app
if "%choice%"=="4" goto status_app
if "%choice%"=="5" goto open_browser
if "%choice%"=="6" goto view_log
if "%choice%"=="7" goto check_env
if "%choice%"=="0" exit /b 0
goto menu

:start_app
call scripts\check_venv.cmd || goto pause_menu
"%PYTHON_EXE%" scripts\runtime_manager.py start --open-browser
goto pause_menu

:stop_app
call scripts\check_venv.cmd || goto pause_menu
"%PYTHON_EXE%" scripts\runtime_manager.py stop
goto pause_menu

:restart_app
call scripts\check_venv.cmd || goto pause_menu
"%PYTHON_EXE%" scripts\runtime_manager.py restart --open-browser
goto pause_menu

:status_app
call scripts\check_venv.cmd || goto pause_menu
"%PYTHON_EXE%" scripts\runtime_manager.py status
goto pause_menu

:check_env
call scripts\check_venv.cmd || goto pause_menu
"%PYTHON_EXE%" scripts\runtime_manager.py doctor
goto pause_menu

:open_browser
start "" "%APP_URL%"
goto menu

:view_log
if exist "logs\funding_terminal.log" (
    notepad "logs\funding_terminal.log"
    goto menu
)
echo Log file does not exist yet.
goto pause_menu

:pause_menu
pause
goto menu
