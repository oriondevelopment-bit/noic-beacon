@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONPATH=%CD%\src;%PYTHONPATH%"
echo NOIC Beacon installer
echo Opening http://127.0.0.1:8760/  — close this window to stop.
where py >nul 2>&1
if %ERRORLEVEL%==0 (
  py -3 -m grok_spot.installer.gui %*
  exit /b %ERRORLEVEL%
)
where python >nul 2>&1
if %ERRORLEVEL%==0 (
  python -m grok_spot.installer.gui %*
  exit /b %ERRORLEVEL%
)
echo Python 3.10+ is required. Install it from https://www.python.org/downloads/
exit /b 1
