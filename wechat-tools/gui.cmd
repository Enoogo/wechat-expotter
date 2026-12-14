@echo off
setlocal EnableExtensions
py -3.11 -c "import tkinter, struct; assert struct.calcsize('P') == 8" >nul 2>nul
if errorlevel 1 goto :path_python
start "" pyw -3.11 "%~dp0gui.py"
exit /b
:path_python
python -c "import tkinter, struct, sys; assert sys.version_info[:2] == (3, 11) and struct.calcsize('P') == 8" >nul 2>nul
if errorlevel 1 goto :missing
start "" pythonw "%~dp0gui.py"
exit /b
:missing
echo [ERROR] Install 64-bit Python 3.11 with tkinter, or open WeChatExpotter.exe.
pause
exit /b 1
