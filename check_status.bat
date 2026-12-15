@echo off
rem ============================================================
rem  ProjectA - setup and health check (self-locating)
rem ============================================================
cd /d "%~dp0"

set PYFILE=data\python_exe.txt
if exist "%PYFILE%" (
  set /p PY=<"%PYFILE%"
) else (
  set PY=python
)

echo ============================================================
echo   ProjectA - setup and health check
echo ============================================================
echo.
echo [1] Environment check
"%PY%" install.py --check
echo.
echo [2] Runtime health check
"%PY%" tools\supervisor.py --check
echo.
echo [3] Store stats (read-only; never creates/migrates DB)
"%PY%" -c "import sys,os; sys.path.insert(0,'.'); from bridge.store import Store; from bridge.reader import load_config; c=load_config('config.yaml'); p=c['storage']['db_path']; print('stats:', Store(p, readonly=True).stats()) if os.path.isfile(p) else print('stats: DB not found (not created)')"
echo.
echo [4] Running processes
tasklist /FI "IMAGENAME eq python.exe" | findstr /I python
echo.
pause
