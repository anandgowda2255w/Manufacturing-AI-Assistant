@echo off
rem MFGAI aggregate store refresh (scheduled by Windows Task Scheduler).
rem   run_aggregation.cmd nightly  -> stores missing days, re-verifies the last 62 closed days against FactoryDB
rem                                   (late / corrected rows) and recomputes changes; once a week, when started
rem                                   between 00:00 and 05:59, re-verifies every stored day (--verify-all)
rem   run_aggregation.cmd hourly   -> stores newly closed days and re-checks the last 7 closed days
rem Both wait up to 5 minutes for the databases right after boot (--wait-for-db, default 300 s).
rem Reads FactoryDB read-only (MFGAI_FACTORY_DSN) and writes only schema mfgai_app (MFGAI_APP_DSN), from src\.env.
setlocal
cd /d "%~dp0.."
if not exist logs mkdir logs
rem Longer statement limit for this background job only (the chat app keeps its 30 s limit).
set MFGAI_FACTORY_STATEMENT_TIMEOUT_MS=180000
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1
if /i "%~1"=="nightly" (
  "..\venv\Scripts\python.exe" scripts\aggregate_fleet.py --mode incremental --recheck-days 62 --verify-all-every-days 7 >> logs\aggregation.log 2>&1
) else (
  "..\venv\Scripts\python.exe" scripts\aggregate_fleet.py --mode incremental --recheck-days 7 >> logs\aggregation.log 2>&1
)
endlocal
