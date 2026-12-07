@echo off
rem Starts the server (and Ollama if it is not running). Press Ctrl+C to stop.
rem Guide: deploy\server\INSTALL.md (Korean). Do not install the server and the device in the same folder.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" start %*
set RC=%ERRORLEVEL%
echo.
pause
exit /b %RC%
