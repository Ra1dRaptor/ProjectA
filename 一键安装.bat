@echo off
rem ProjectA one-click installer (ASCII only)
cd /d "%~dp0"
title ProjectA Setup
echo ============================================================
echo  ProjectA Setup
echo  Extract to a simple path like D://ProjectA (no spaces).
echo ============================================================
set PYFILE=data\python_exe.txt
if exist "%PYFILE%" (
  set /p PY=<"%PYFILE%"
) else (
  set PY=python
)
"%PY%" install.py
echo.
echo If installation succeeded, double-click the console launcher.
pause
