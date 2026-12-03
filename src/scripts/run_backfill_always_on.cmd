@echo off
rem One-time COSMOS cache backfill: stores every machine's whole recorded history in cosmos_app
rem (daily results, plant-day half days, production-screen shifts), so complete-dataset questions read
rem the cache instead of DigiFAC's raw history.
rem
rem Run it on a PC that stays on until it finishes (several hours):
rem   1. Copy this project there (with its venv) and put the same src\.env next to it
rem      (COSMOS_DIGIFAC_DSN = DigiFAC read-only, COSMOS_APP_DSN = writable COSMOS role for cosmos_app).
rem   2. Run src\database\admin\create_all_daily_views.sql first - the backfill then reads the views, which is
rem      faster. It creates objects in the DigiFAC database: do not run it on the customer database without approval.
rem   3. Stop the "Aggregation hourly" / "Aggregation nightly" tasks on other PCs while this runs: only one
rem      aggregation may run at a time, and this script waits for a running one to finish.
rem   4. Double-click this file, or:  scripts\run_backfill_always_on.cmd [workers]
rem      workers = machines computed at the same time (default 3; 1 is gentlest on the database).
rem
rem Safe to stop and start again: work is committed per chunk and a re-run continues where it stopped.
rem Progress and an ETA per machine go to logs\backfill.log (and this window).
rem Reads DigiFAC read-only; writes ONLY schema cosmos_app. Creates no database objects.
setlocal
cd /d "%~dp0.."
if not exist logs mkdir logs
set WORKERS=%~1
if "%WORKERS%"=="" set WORKERS=3
rem long statements are fine for this background job (the chat app keeps its 30 s limit)
set COSMOS_DIGIFAC_STATEMENT_TIMEOUT_MS=600000
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1
set PY=..\venv\Scripts\python.exe
if not exist "%PY%" (
  echo Python virtual environment not found at %CD%\%PY% - create it first ^(see README^).
  exit /b 2
)
echo %date% %time%  backfill starting with %WORKERS% worker^(s^)  >> logs\backfill.log
:retry
"%PY%" scripts\aggregate_fleet.py --mode backfill --workers %WORKERS% --wait-for-db 1800 >> logs\backfill.log 2>&1
set RC=%ERRORLEVEL%
rem another aggregation run held the lock: wait 10 minutes and try again (it exits 0 with this message)
if %RC%==0 (
  powershell -NoProfile -Command "if ((Get-Content logs\backfill.log -Tail 3) -match 'Another aggregation run is in progress') { exit 1 } else { exit 0 }"
  if errorlevel 1 (
    echo %date% %time%  another aggregation run is active - retrying in 10 minutes  >> logs\backfill.log
    timeout /t 600 /nobreak > nul
    goto retry
  )
)
echo %date% %time%  backfill finished with exit code %RC%  >> logs\backfill.log
echo Backfill finished with exit code %RC%. Details: %CD%\logs\backfill.log
endlocal & exit /b %RC%
