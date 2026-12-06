@echo off
setlocal
rem cmd.exe runs a planted py.exe or python.exe from the current folder before searching PATH; this turns that off.
set "NoDefaultCurrentDirectoryInExePath=1"
rem Thin wrapper: model-setup is implemented once, in Python (utils\model_setup.py), for every OS.
where $PATH:py >nul 2>nul && ( py -3 "%~dp0..\..\utils\model_setup.py" %* & goto :done )
where $PATH:python >nul 2>nul && ( python "%~dp0..\..\utils\model_setup.py" %* & goto :done )
echo model-setup needs Python 3 (standard library only, nothing to pip install).
echo Install it with:  winget install Python.Python.3.12   (or https://www.python.org/downloads/)
exit /b 1
:done
set "rc=%errorlevel%"
if not "%rc%"=="0" pause
exit /b %rc%
