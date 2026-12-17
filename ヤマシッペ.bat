@echo off
cd /d "%~dp0"
title Yamashippe
".venv\Scripts\python.exe" -m app.launcher
echo.
pause
