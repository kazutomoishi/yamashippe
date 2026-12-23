@echo off
cd /d "%~dp0"
title Yamashippe setup
echo.
echo  Yamashippe: installing (first time only, 3-10 minutes)...
echo.
where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)
%PY% --version
if errorlevel 1 (
  echo  Python is not installed. Please install Python 3.11 or later from https://www.python.org/
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" %PY% -m venv .venv
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo  Install failed. Please check the internet connection and run setup.bat again.
  pause
  exit /b 1
)
echo.
echo  Done. Next, double-click "start.bat" to open Yamashippe.
echo.
pause
