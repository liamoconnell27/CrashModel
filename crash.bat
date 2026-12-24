@echo off
rem Shortcut for every command of this program. See README.md
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto nosetup
if "%~1"=="test" goto test
if "%~1"=="backtest" goto backtest
if "%~1"=="schedule" goto schedule
if "%~1"=="unschedule" goto unschedule
".venv\Scripts\python.exe" trade.py %*
exit /b %errorlevel%

:test
".venv\Scripts\python.exe" -m pytest -q
exit /b %errorlevel%

:backtest
".venv\Scripts\python.exe" crash_model.py %*
exit /b %errorlevel%

:schedule
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0schedule.ps1"
exit /b %errorlevel%

:unschedule
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0schedule.ps1" -Remove
exit /b %errorlevel%

:nosetup
echo Run setup first:  .\setup
exit /b 1
