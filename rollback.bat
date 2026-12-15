@echo off
setlocal
rem ============================================================
rem  ProjectA - rollback to a specific version (STABLE ENTRY)
rem
rem  Why this file exists:
rem    tools\update.py itself gets replaced during an upgrade/rollback.
rem    If the old version of update.py lacks newer flags such as
rem    --rollback-to, you cannot roll forward again with it.
rem    This script only uses --from, which exists in EVERY version.
rem
rem  Usage:  rollback.bat 1.4.0
rem
rem  Exit codes:
rem    0  updater succeeded
rem    N  exact non-zero exit code returned by tools\update.py
rem    1  bad usage, missing package, or missing tools\update.py
rem    2  no usable Python interpreter found
rem ============================================================
cd /d "%~dp0"

if "%~1"=="" (
  echo Usage: rollback.bat ^<version^>      e.g. rollback.bat 1.4.0
  echo Available versions:
  if exist "dist\*.zip" dir /b "dist\*.zip"
  exit /b 1
)

rem Resolve the interpreter the same way the service does:
rem data\python_exe.txt first, then .venv\Scripts\python.exe, then PATH.
set "PY="
set "PYFILE=data\python_exe.txt"
if not exist "%PYFILE%" goto :try_venv
set "OLDCP="
for /f "tokens=2 delims=:" %%c in ('chcp') do set "OLDCP=%%c"
chcp 65001 >nul 2>&1
for /f "usebackq tokens=* delims=" %%i in ("%PYFILE%") do if not defined PY set "PY=%%~i"
if defined OLDCP chcp %OLDCP% >nul 2>&1
if defined PY if not exist "%PY%" if "%PY:~0,1%"=="?" set "PY=%PY:~1%"
if not defined PY goto :try_venv
if exist "%PY%" goto :have_py
echo [WARN] Interpreter listed in %PYFILE% was not found: "%PY%"
set "PY="
:try_venv
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if defined PY goto :have_py
if exist "%SystemRoot%\System32\where.exe" (
  "%SystemRoot%\System32\where.exe" python >nul 2>&1 && set "PY=python"
)
if defined PY goto :have_py
echo [ERROR] No Python interpreter found. Set data\python_exe.txt or install .venv, then retry.
exit /b 2
:have_py

set "ZIP="
for %%F in ("dist\*_v%~1_*.zip") do set "ZIP=%%~fF"
if not defined ZIP for %%F in ("backup\versions\*_v%~1_*.zip") do set "ZIP=%%~fF"

if not defined ZIP (
  echo Package for version %~1 not found in dist\ or backup\versions\
  echo Download it from the library folder ProjectA, put it into dist\, then retry.
  exit /b 1
)

if not exist "tools\update.py" (
  echo [ERROR] tools\update.py not found in "%CD%"
  exit /b 1
)

echo Rolling back to v%~1 using "%ZIP%"
"%PY%" tools\update.py --from "%ZIP%"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [FAILED] Rollback to v%~1 failed with exit code %RC%.
  echo Check the updater output above; the rollback is not reported as complete.
  exit /b %RC%
)
echo.
echo Done. Restart the service: stop the ProjectA window, then double-click run_bridge.bat
exit /b 0
