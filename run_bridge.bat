@echo off
rem ============================================================
rem  Elevation guard (v6.5.24)
rem  UIPI blocks keyboard/mouse injection when this process runs at a
rem  lower integrity level than WeChat. Every start must be elevated:
rem  if this window is not elevated it re-launches itself through UAC
rem  and exits. Kept pure ASCII (cmd.exe parses .bat as GBK).
rem ============================================================
rem  fltmc is readable by any user and fails when not elevated; more reliable
rem  than "net session" for standard accounts.
fltmc >nul 2>&1
if not errorlevel 1 goto elevated

rem  Already tried to elevate once and still not elevated (UAC declined, or the
rem  account is not in the Administrators group). Stop here instead of looping
rem  the UAC prompt forever.
if defined PROJECTA_ELEVATION_TRIED (
  echo ============================================================
  echo  ProjectA was NOT started: this window still has no admin rights.
  echo  Either the UAC prompt was declined, or this Windows account is not
  echo  an administrator. Ask an administrator to start it, or add the
  echo  account to the Administrators group.
  echo ============================================================
  pause
  exit /b 1
)

set PROJECTA_ELEVATION_TRIED=1
echo ============================================================
echo  ProjectA requires administrator privileges.
echo  Reason: WeChat runs at a higher integrity level than a normal
echo  process, and Windows UIPI drops every synthetic keystroke sent
echo  from a lower level. Without elevation the assistant can read
echo  messages but cannot type into WeChat.
echo.
echo  A UAC prompt will appear now. Please choose Yes.
echo ============================================================
powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
if errorlevel 1 (
  echo.
  echo Elevation was declined or failed. The assistant was NOT started.
  echo Right-click run_bridge.bat and choose Run as administrator.
  pause
  exit /b 1
)
exit /b 0

:elevated

title ProjectA Service - RUNNING. DO NOT CLOSE THIS WINDOW.
cd /d "%~dp0"

echo ============================================================
echo  ProjectA guard window - RUNNING. DO NOT CLOSE.
echo  Status: check_status.bat    WeChat: projecta debug  then  status
echo ============================================================

set PYFILE=data\python_exe.txt
if exist "%PYFILE%" (
  set /p PY=<"%PYFILE%"
) else (
  set PY=python
)

if not exist "logs" mkdir "logs"

rem v2.1.3: force UTF-8 stdio (planned-task session defaults to GBK)
set PYTHONIOENCODING=utf-8

echo [%DATE% %TIME%] launcher start >> "logs\launcher.log"
rem v2.2.0: stream supervisor console (healthcheck/watchdog events) to the
rem window so it is never blank; file logging continues via setup_logging.
"%PY%" -u tools\supervisor.py
set "BRIDGE_RC=%ERRORLEVEL%"
echo [%DATE% %TIME%] launcher exit code=%BRIDGE_RC% >> "logs\launcher.log"
exit /b %BRIDGE_RC%
