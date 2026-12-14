@echo off
setlocal
cd /d "%~dp0"
set "SCRIPT=%~dp0WT_Launcher.py"
set "LOG_DIR=%~dp0logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"
set "BOOT_LOG=%LOG_DIR%\launcher_headless.log"

rem WT Launcher - single entry for dev and intranet machines.
rem Always elevated; starts windowless via pythonw and appends startup
rem stderr to logs\launcher_headless.log. Interpreter order:
rem   1) portable Python D:\wt_python (intranet; edit the path if moved)
rem   2) pyw -3.11 / pythonw (dev machine)
rem   3) py / python console fallback (visible errors)
rem
rem NOTE: keep this file ASCII-only. cmd.exe parses .bat lines in the OEM
rem code page (936 on Chinese Windows); UTF-8 Chinese comments split
rem commands and print garbled "not recognized" errors in the console.

rem Portable Python root (intranet). Edit this one line if extracted elsewhere.
set "PORTABLE=D:\wt_python"

set "PY="
set "PYW="
set "PY_ARGS="
set "PYW_ARGS="

if exist "%PORTABLE%\python.exe" (
    set "PY=%PORTABLE%\python.exe"
    if exist "%PORTABLE%\pythonw.exe" set "PYW=%PORTABLE%\pythonw.exe"
) else (
    for /f "delims=" %%P in ('where pyw.exe 2^>nul') do set "PYW=%%P"
    if defined PYW (
        pyw -3.11 --version >nul 2>&1
        if not errorlevel 1 set "PYW_ARGS=-3.11"
    ) else (
        for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do set "PYW=%%P"
    )
    if not defined PYW (
        where py.exe >nul 2>nul
        if not errorlevel 1 (
            set "PY=py"
            set "PY_ARGS=-3.11"
        ) else (
            where python.exe >nul 2>nul
            if not errorlevel 1 set "PY=python"
        )
    )
)

rem Guard against an elevation loop: the elevated restart passes --elevated,
rem and the elevated instance jumps straight to :run.
rem net session depends on the Server/LanmanServer services, which are often
rem stopped on desktop machines; an already-elevated process would still fail
rem that check and loop through RunAs. The marker adds at most one extra UAC.
if /i "%~1"=="--elevated" goto :run

net session >nul 2>&1
if errorlevel 1 (
    echo Requesting administrator privileges...
    if defined PYW (
        powershell -NoProfile -Command "Start-Process -FilePath '%PYW%' -ArgumentList '%PYW_ARGS% \"%SCRIPT%\"' -Verb RunAs" >nul 2>&1
    ) else (
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '--elevated' -Verb RunAs" >nul 2>&1
    )
    if errorlevel 1 (
        echo.
        echo WT Automation must run as Administrator.
        echo Please re-run this launcher and accept the UAC prompt.
        pause
        exit /b 1
    )
    exit /b 0
)

:run
if defined PYW (
    start "" "%PYW%" %PYW_ARGS% "%SCRIPT%" >> "%BOOT_LOG%" 2>&1
    exit /b 0
)

if defined PY (
    if defined PY_ARGS (
        %PY% %PY_ARGS% "%SCRIPT%"
        if errorlevel 1 %PY% "%SCRIPT%"
    ) else (
        %PY% "%SCRIPT%"
    )
    pause
    exit /b %errorlevel%
)

echo No usable Python found.
echo Intranet: extract wt_python_portable.zip to D:\wt_python,
echo or edit the portable Python path at the top of this file.
pause
exit /b 1