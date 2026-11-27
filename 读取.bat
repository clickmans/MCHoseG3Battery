@echo off
cd /d "%~dp0"
title MCHOSE G3 battery reader
echo ==========================================================
echo   MCHOSE G3 2.4G battery reader (read-only)
echo   The mouse reports its level about every 48 seconds,
echo   so the first number may take up to a minute.
echo ==========================================================
echo.

set "PY="
python -c "import hid" >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
  py -3 -c "import hid" >nul 2>nul
  if not errorlevel 1 set "PY=py -3"
)
if not defined PY (
  echo [ERROR] No Python with hidapi found.
  echo   Try:  python -m pip install hidapi
  echo.
  pause
  exit /b 1
)

echo Using: %PY%
echo.
%PY% read.py --once --wait 60 --html
if exist "%~dp0battery.html" start "" "%~dp0battery.html"
echo.
echo Card opened. Now watching in this window; close it to stop.
%PY% read.py --watch 65 --html
pause
