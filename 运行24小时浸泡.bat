@echo off
setlocal
cd /d "%~dp0"
rem ============================================================
rem  ProjectA - 24h soak test launcher
rem  Pure ASCII only (cmd.exe parses .bat as GBK).
rem  Self-locating: use %~dp0 so this folder can live anywhere.
rem  v4 (audit E-3): was UTF-8 BOM + non-ASCII text + a dead hardcoded
rem  user-specific python path; now uses the local .venv interpreter.
rem ============================================================
title ProjectA 24h Soak Test - KEEP THIS WINDOW OPEN
echo ============================================================
echo  ProjectA v3 - 24h soak test
echo  Keep this window open. To stop: close it, or press Ctrl+C.
echo ============================================================
echo.

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [WARN] .venv not found, trying python on PATH...
  set "PY=python"
)

"%PY%" tools\soak_v3.py --hours 24 --interval 1
set RC=%errorlevel%
echo.
echo Done. Reports: data\eval\soak_*.json   (exit code %RC%)
pause
