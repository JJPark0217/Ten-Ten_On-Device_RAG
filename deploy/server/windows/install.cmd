@echo off
rem Server install for Windows x64: checks prerequisites, makes the certificate and settings, opens the firewall, shows the connection info.
rem Guide: deploy\server\INSTALL.md (Korean). Do not install the server and the device in the same folder.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" install %*
set RC=%ERRORLEVEL%
echo.
pause
exit /b %RC%
