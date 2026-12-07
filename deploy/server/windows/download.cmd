@echo off
rem Downloads missing server prerequisites (internet needed). Shows sizes and asks before downloading.
rem Guide: deploy\server\INSTALL.md (Korean). Do not install the server and the device in the same folder.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" download %*
set RC=%ERRORLEVEL%
echo.
pause
exit /b %RC%
