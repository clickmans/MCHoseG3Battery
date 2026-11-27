@echo off
cd /d "%~dp0"
echo ==========================================================
echo   Build MCHoseG3Battery.exe (single file, no console)
echo ==========================================================
echo.

set "PY="
python -c "import PyInstaller" >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
  py -3 -c "import PyInstaller" >nul 2>nul
  if not errorlevel 1 set "PY=py -3"
)
if not defined PY (
  echo [ERROR] PyInstaller not found. Install it first:
  echo     python -m pip install pyinstaller
  echo.
  pause
  exit /b 1
)

echo [1/3] regenerate assets/app.ico
%PY% tools\make_icon.py
if errorlevel 1 goto :fail
echo.

echo [2/3] pyinstaller
%PY% -m PyInstaller --noconfirm --clean build.spec
if errorlevel 1 goto :fail
echo.

echo [3/3] result
if exist "dist\MCHoseG3Battery.exe" (
  for %%F in ("dist\MCHoseG3Battery.exe") do echo   dist\MCHoseG3Battery.exe  %%~zF bytes
  echo.
  echo Done. Copy that exe anywhere and double-click it.
) else (
  echo [ERROR] dist\MCHoseG3Battery.exe not found.
)
echo.
pause
exit /b 0

:fail
echo.
echo [ERROR] build failed, see the output above.
pause
exit /b 1
