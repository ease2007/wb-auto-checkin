@echo off
rem WorkBuddy cloud check-in / travel manager.
rem Usage: wb_cloud.cmd setup  (or: sync, update, status, trigger signin, trigger travel, uninstall)
setlocal
set "SCRIPT=%~dp0wb_cloud.py"
set "PY="

rem 1) Prefer the Python bundled with WorkBuddy.
for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
rem 2) Fall back to python / py on PATH.
if not defined PY for /f "delims=" %%I in ('where python 2^>nul') do if not defined PY set "PY=%%I"
if not defined PY for /f "delims=" %%I in ('where py 2^>nul') do if not defined PY set "PY=%%I"
if not defined PY (
  echo Python 3 not found. Install Python or edit PY in wb_cloud.cmd.
  exit /b 1
)

"%PY%" "%SCRIPT%" %*
exit /b %ERRORLEVEL%
