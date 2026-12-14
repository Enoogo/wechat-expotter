@echo off
rem Command line export. ASCII only.
setlocal EnableExtensions
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
set "CODE=%ERRORLEVEL%"
echo.
echo exit code: %CODE%
pause
endlocal
& exit /b %CODE%
