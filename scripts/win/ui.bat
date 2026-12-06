@echo off
setlocal
rem cmd.exe runs a planted py.exe or python.exe from the current folder before searching PATH; this turns that off.
set "NoDefaultCurrentDirectoryInExePath=1"
rem Double-click launcher: opens the simple model setup page in your browser.
call "%~dp0model-setup.bat" --ui %*
exit /b %errorlevel%
