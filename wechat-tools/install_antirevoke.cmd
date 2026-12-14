@echo off
rem ============================================================
rem  WeChat anti-revoke installer / repairer
rem  NOTE: keep this file ASCII-only (cmd.exe chokes on UTF-8 batch
rem  files and on a UTF-8 BOM). Chinese messages come from Python.
rem ============================================================
setlocal EnableExtensions
set "HERE=%~dp0"
set "PYTHONPATH=%HERE%lib"
set "PYTHONIOENCODING=utf-8"

set "PY="
if not defined PY for /f "delims=" %%i in ('where python.exe 2^>nul') do if not defined PY set "PY=%%i"

if not defined PY (
  echo [ERROR] python.exe not found. Install Python 3.11 first.
  pause
  exit /b 1
)

echo ============================================================
echo  WeChat anti-revoke: install database triggers
echo ------------------------------------------------------------
echo  What happens now:
echo    1. WeChat will be closed to release its databases
echo    2. Triggers are stored in the local WeChat databases
echo    3. WeChat is restarted if it was open, and startup checks are enabled
echo  Installed triggers stay active when the exporter is closed.
echo ------------------------------------------------------------
echo  If WeChat cannot be closed automatically, please quit it from
echo  the tray icon. This script waits up to 10 minutes.
echo ============================================================
echo.

"%PY%" "%HERE%antirevoke.py" install --wait 600 --restart-wechat
set "CODE=%ERRORLEVEL%"

echo.
if not "%CODE%"=="0" goto failed

"%PY%" "%HERE%antirevoke.py" autostart
echo.
echo [OK] anti-revoke installed.
echo      Test it: somebody sends a message, then recalls it.
echo      The message should stay, plus a small system line
echo      "tried to recall the above message".
echo      GUI (status / selftest / settings): gui.cmd
goto done

:failed
echo [FAILED] exit code %CODE%
echo.
echo See the logs: "%HERE%logs"
echo If WeChat runs as administrator, use the GUI to approve
echo administrator access:
echo     gui.cmd  -^>  "Fang Che Hui" tab  -^>  Install / Repair
goto done

:done
echo.
pause
endlocal
