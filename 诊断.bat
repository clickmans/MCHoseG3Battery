@echo off
cd /d "%~dp0"
title MCHOSE G3 battery probe
echo ==========================================================
echo   MCHOSE G3 2.4G battery probe  (read-only, no writes)
echo   Steps 1-5 run automatically. You press ENTER twice.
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
%PY% run.py
set "RC=%errorlevel%"
echo.
echo ------------------------------------------------
echo exit code : %RC%
echo report    : %~dp0report.txt
if exist "%~dp0report.txt" echo report size: %~zreport.txt bytes
echo ------------------------------------------------
if exist "%~dp0report.txt" start "" notepad "%~dp0report.txt"
echo.
echo Window stays open until you press a key.
pause >nul
