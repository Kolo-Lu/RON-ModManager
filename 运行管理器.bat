@echo off
setlocal
set "SCRIPT=%~dp0ron_mod_web.py"

if not exist "%SCRIPT%" (
  echo ron_mod_web.py not found next to run.bat.
  pause
  exit /b 1
)

set "PYEXE="
if defined RONMM_PYTHON set "PYEXE=%RONMM_PYTHON%"

if not defined PYEXE if exist "%~dp0python\python.exe" set "PYEXE=%~dp0python\python.exe"

if not defined PYEXE (
  python -c "import sys" >nul 2>nul
  if not errorlevel 1 (
    for /f "delims=" %%I in ('where python 2^>nul') do (
      if not defined PYEXE set "PYEXE=%%I"
    )
  )
)

if not defined PYEXE (
  for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%~D\python.exe" set "PYEXE=%%~D\python.exe"
  )
)

if not defined PYEXE (
  for /d %%D in ("%ProgramFiles%\Python3*") do (
    if exist "%%~D\python.exe" set "PYEXE=%%~D\python.exe"
  )
)

if not defined PYEXE (
  echo RON Mod Manager: Python 3.10+ was not found.
  echo Install Python 3 from https://www.python.org/downloads/ and try again.
  pause
  exit /b 1
)

"%PYEXE%" -u "%SCRIPT%"
if errorlevel 1 pause
exit /b %errorlevel%
