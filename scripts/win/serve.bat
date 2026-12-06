@echo off
setlocal
rem cmd.exe runs a planted py.exe or python.exe from the current folder before searching PATH; this turns that off.
set "NoDefaultCurrentDirectoryInExePath=1"
rem Double-click launcher for Windows. Runs serve.ps1 without needing to change PowerShell's execution policy.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0serve.ps1" %*
set "rc=%errorlevel%"
if not "%rc%"=="0" pause
exit /b %rc%
