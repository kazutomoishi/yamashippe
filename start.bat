@echo off
cd /d "%~dp0"
title Yamashippe
if not exist ".venv\Scripts\python.exe" (
  echo  Please run setup.bat first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m app.launcher
echo.
pause
