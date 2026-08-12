@echo off
setlocal

set "BACKUP_DIR=D:\FUNDING\postgres\backups"
if not exist "%BACKUP_DIR%" mkdir "%BACKUP_DIR%"

set "PG_DUMP="
for %%P in (pg_dump.exe) do if not "%%~$PATH:P"=="" set "PG_DUMP=%%~$PATH:P"
if not defined PG_DUMP if exist "D:\FUNDING\postgres\bin\pg_dump.exe" set "PG_DUMP=D:\FUNDING\postgres\bin\pg_dump.exe"
if not defined PG_DUMP for /d %%D in ("%ProgramFiles%\PostgreSQL\*") do if exist "%%~fD\bin\pg_dump.exe" set "PG_DUMP=%%~fD\bin\pg_dump.exe"
if not defined PG_DUMP (
  echo pg_dump.exe was not found in PATH or standard PostgreSQL locations.
  exit /b 1
)

for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HH-mm"') do set "STAMP=%%I"
set "BACKUP_FILE=%BACKUP_DIR%\funding_terminal_%STAMP%.backup"

"%PG_DUMP%" -Fc -d funding_terminal -f "%BACKUP_FILE%"
if errorlevel 1 (
  echo Backup failed.
  exit /b 1
)

echo Backup created: %BACKUP_FILE%
endlocal
