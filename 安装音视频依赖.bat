@echo off
setlocal
rem ============================================================
rem  ProjectA - optional audio/video dependency installer
rem  Pure ASCII only (cmd.exe parses .bat as GBK).
rem
rem  Reuses the interpreter the service actually runs with:
rem    1) data\python_exe.txt   2) .venv\Scripts\python.exe   3) python on PATH
rem  Optional dependency installation still goes through the normal entry
rem  tools\fetch_media_deps.py.
rem
rem  Exit codes:
rem    0  success
rem    1  cannot enter the project directory
rem    2  no usable Python interpreter found
rem    3  tools\fetch_media_deps.py not found
rem    N  exact non-zero exit code returned by tools\fetch_media_deps.py
rem  Set PROJECTA_NO_PAUSE=1 for non-interactive runs.
rem ============================================================
cd /d "%~dp0"
if errorlevel 1 (
  echo [ERROR] Cannot enter project directory "%~dp0"
  exit /b 1
)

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
if not "%PROJECTA_NO_PAUSE%"=="1" pause
exit /b 2
:have_py

if not exist "tools\fetch_media_deps.py" (
  echo [ERROR] tools\fetch_media_deps.py not found in "%CD%"
  if not "%PROJECTA_NO_PAUSE%"=="1" pause
  exit /b 3
)

echo Using Python interpreter: %PY%
"%PY%" tools\fetch_media_deps.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [FAILED] Audio/video dependency setup failed with exit code %RC%.
  if not "%PROJECTA_NO_PAUSE%"=="1" pause
  exit /b %RC%
)
echo.
echo Done. Audio/video dependencies are ready.
if not "%PROJECTA_NO_PAUSE%"=="1" pause
exit /b 0
