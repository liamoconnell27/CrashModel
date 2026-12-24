@echo off
rem Prepares this folder once: a private copy of Python with the packages the program needs.
cd /d "%~dp0"
set "PY=py -3"
%PY% -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul
if not errorlevel 1 goto found
set "PY=python"
%PY% -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul
if not errorlevel 1 goto found
echo Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/
echo then close and reopen VS Code and run setup again.
exit /b 1

:found
echo Preparing Python. This takes a few minutes...
if not exist ".venv\Scripts\python.exe" %PY% -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed
if not exist ".env" copy ".env.example" ".env" >nul
echo.
echo Setup is finished. Next: open the file .env, fill in your two keys and save it.
echo Then type:  .\crash check
exit /b 0

:failed
echo Setup did not finish. The lines above say why.
exit /b 1
