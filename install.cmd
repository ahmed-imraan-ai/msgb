@echo off
rem Sets up msgb on Windows. Double-click this file, or run it from cmd. See install.ps1 for what it does.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
if errorlevel 1 set MSGB_FAILED=1
echo %cmdcmdline% | find /i "%~nx0" >nul && timeout /t 15 2>nul
if defined MSGB_FAILED exit /b 1
