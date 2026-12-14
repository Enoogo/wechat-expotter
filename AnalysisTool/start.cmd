@echo off
setlocal EnableExtensions
py -3.11 -c "import tkinter" >nul 2>nul
if errorlevel 1 goto :path_python
py -3.11 "%~dp0wechat_analysis.py" %*
exit /b %errorlevel%
:path_python
python -c "import tkinter" >nul 2>nul
if errorlevel 1 goto :missing
python "%~dp0wechat_analysis.py" %*
exit /b %errorlevel%
:missing
echo [ERROR] Python with tkinter was not found. Install Python 3.11 or open AnalysisTool.exe.
pause
exit /b 1
