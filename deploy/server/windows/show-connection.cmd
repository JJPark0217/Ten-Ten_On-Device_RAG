@echo off
rem Shows the server address, port and confirmation code again.
rem Guide: deploy\server\INSTALL.md (Korean). Do not install the server and the device in the same folder.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" show-connection %*
set RC=%ERRORLEVEL%
echo.
pause
exit /b %RC%
