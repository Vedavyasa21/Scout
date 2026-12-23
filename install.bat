@echo off
rem Installs Scout into .venv next to this file. "install.bat /quiet" asks nothing.
setlocal
cd /d "%~dp0"

set "PY="
for %%P in ("py -3" "python") do if not defined PY (
  %%~P -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && set "PY=%%~P"
)
if not defined PY (
  echo Scout needs Python 3.11 or newer: https://www.python.org/downloads/
  echo Tick "Add python.exe to PATH" while installing, then run this file again.
  goto :failed
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating .venv ...
  %PY% -m venv .venv || goto :failed
)
echo Installing Scout. This downloads its Python packages ...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -e . || goto :failed
if /i "%~1"=="/quiet" goto :done

".venv\Scripts\python.exe" -m scout init || echo You can run ".venv\Scripts\scout init" again later.
choice /m "Download the offline speech model for Hey Scout (about 40 MB)"
if not errorlevel 2 ".venv\Scripts\python.exe" -m scout wake-setup
choice /m "Start Scout when you sign in to Windows"
if not errorlevel 2 ".venv\Scripts\python.exe" -m scout autostart on
call "%~dp0run_overlay.bat"

:done
echo Scout is installed. Start it any time with run_overlay.bat
exit /b 0

:failed
echo Scout was not installed.
if /i not "%~1"=="/quiet" pause
exit /b 1
