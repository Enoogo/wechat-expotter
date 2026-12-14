@echo off
setlocal EnableExtensions
pushd "%~dp0" || exit /b 1
set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto check
py -3.11 -c "import struct, tkinter; assert struct.calcsize('P') == 8" >nul 2>nul
if errorlevel 1 goto fallback
py -3.11 -m venv .venv || goto fail
goto check
:fallback
python -c "import sys, struct, tkinter; assert sys.version_info[:2] == (3, 11) and struct.calcsize('P') == 8" >nul 2>nul || goto fail
python -m venv .venv || goto fail
:check
"%PY%" -c "import PIL, Crypto, imageio_ffmpeg" >nul 2>nul
if not errorlevel 1 goto launch
"%PY%" -m pip install -r requirements.txt || goto fail
:launch
"%PY%" wechat-tools\gui.py || goto fail
popd
exit /b 0
:fail
echo Setup or launch failed. Check Python 3.11 x64, Tk and pip, or download the Windows ZIP.
popd
pause
exit /b 1
