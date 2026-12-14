@echo off
rem Verifies that .venv exists, that its Python can start and that the project is installed.
rem Usage from a .bat in the project root:  call scripts\check_venv.cmd || goto failed
setlocal
set "VENV_DIR=%~dp0..\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo ERROR: Virtual environment not found: .venv\Scripts\python.exe
    echo Install Python 3.14 and run repair_venv.bat in the project folder.
    exit /b 1
)

"%VENV_PY%" -c "import funding_terminal" >nul 2>&1
if not errorlevel 1 exit /b 0

echo ERROR: .venv exists, but its Python does not start or the project is not installed.
echo This usually happens after reinstalling Windows, renaming the Windows user
echo or upgrading Python: .venv still points to the old Python location.
if exist "%VENV_DIR%\pyvenv.cfg" (
    for /f "tokens=1,* delims==" %%A in ('findstr /b /c:"home" "%VENV_DIR%\pyvenv.cfg"') do echo .venv expects Python here:%%B
)
echo.
echo Fix: install Python 3.14 from python.org, then run repair_venv.bat.
exit /b 1
