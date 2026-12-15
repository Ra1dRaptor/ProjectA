@echo off
setlocal
cd /d "%~dp0"
title ProjectA Console
echo ============================================================
echo  ProjectA Console
echo  Keep this window open while you use the console.
echo ============================================================
echo.

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [WARN] .venv not found, trying python on PATH...
  set "PY=python"
)

"%PY%" -m bridge.web.console --port 625 --open
set RC=%errorlevel%
echo.
echo ------------------------------------------------------------
echo Console exited with code %RC%.
if not "%RC%"=="0" echo If it exited immediately, read the messages above.
echo ------------------------------------------------------------
pause
