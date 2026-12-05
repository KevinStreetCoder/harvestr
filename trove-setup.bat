@echo off
REM ===========================================================================
REM  Trove setup doctor: detect, auto-install, auto-connect.
REM
REM  Runs trove_doctor.py in the console so you can read the report. It checks
REM  Python + packages, the recorder's external tools, whether the local
REM  services are up, and runs the signed account handshake. Safe to re-run.
REM
REM    trove-setup.bat
REM
REM  Exit code 0 = everything required passed; non-zero = something to fix.
REM ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"

set "PY="
for /f "delims=" %%P in ('where python.exe 2^>nul') do (
    if not defined PY set "PY=%%P"
)
if not defined PY goto :nopython

"%PY%" -m trove_doctor
exit /b %errorlevel%

:nopython
echo ERROR: could not find python on PATH.
echo Install Python 3, then run:  python -m trove_doctor
exit /b 1
