@echo off
setlocal
rem cmd.exe runs a planted py.exe or python.exe from the current folder before searching PATH; this turns that off.
set "NoDefaultCurrentDirectoryInExePath=1"
rem Thin wrapper: detect-tools is implemented once, in Python (utils\detect_tools.py), for every OS.
where $PATH:py >nul 2>nul && ( py -3 "%~dp0..\..\utils\detect_tools.py" %* & goto :done )
where $PATH:python >nul 2>nul && ( python "%~dp0..\..\utils\detect_tools.py" %* & goto :done )
echo detect-tools needs Python 3 (standard library only, nothing to pip install).
echo Install it with:  winget install Python.Python.3.12   (or https://www.python.org/downloads/)
exit /b 1
:done
exit /b %errorlevel%
