@echo off
setlocal
title Watt Desk - live PC power and DESCO bill
cd /d "%~dp0"

set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  echo.
  echo   Python 3 was not found on this PC.
  echo   Install it from https://www.python.org/downloads/ and tick
  echo   "Add python.exe to PATH", then run this file again.
  echo.
  pause
  exit /b 1
)

echo.
echo   Starting Watt Desk...
echo   The dashboard opens in your browser at http://localhost:7777
echo   Keep this window open while you use it. Press Ctrl+C to stop.
echo.

set "PYTHONUNBUFFERED=1"
%PY% server.py --open

if errorlevel 1 (
  echo.
  echo   Watt Desk stopped with an error. See the message above.
  pause
)
endlocal
