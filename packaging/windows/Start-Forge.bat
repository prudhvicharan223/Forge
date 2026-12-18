@echo off
setlocal
cd /d "%~dp0"
title Forge workspace

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 agent.py --serve --open
  goto :end
)

where python >nul 2>nul
if %errorlevel%==0 (
  python agent.py --serve --open
  goto :end
)

echo.
echo Python 3.9 or newer was not found on this PC.
echo.
echo Option 1: Download Forge-Windows.exe from the Releases page. It needs no Python.
echo Option 2: Install Python from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this file again.
echo.
pause

:end
endlocal
