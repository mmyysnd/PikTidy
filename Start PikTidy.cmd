@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\Start-PikTidy.ps1" %*
if errorlevel 1 pause
