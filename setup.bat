@echo off
setlocal
cd /d "%~dp0"
set "PYTHON_EXE="
if exist "%LOCALAPPDATA%\Python\pythoncore-3.15-64\python.exe" set "PYTHON_EXE=%LOCALAPPDATA%\Python\pythoncore-3.15-64\python.exe"
if not defined PYTHON_EXE (
  where py >nul 2>nul
  if not errorlevel 1 set "PYTHON_EXE=py"
)
if not defined PYTHON_EXE (
  where python >nul 2>nul
  if not errorlevel 1 set "PYTHON_EXE=python"
)
if not defined PYTHON_EXE (
  echo Python 3.10 or newer was not found. Install Python from python.org, then run setup.bat again.
  exit /b 1
)
if "%PYTHON_EXE%"=="py" (
  py -3 -m venv .venv
) else (
  "%PYTHON_EXE%" -m venv .venv
)
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 exit /b 1
echo Setup complete. Start FlowPilot with run.bat.
