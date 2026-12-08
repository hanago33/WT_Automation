@echo off
rem ===========================================================================
rem  WT Automation - post-install self check
rem  Exit code 0 = all pass (warnings allowed), 1 = at least one failure.
rem  Keep this file ASCII-only: cmd may parse it under GBK before chcp applies.
rem ===========================================================================
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "ROOT=%~dp0"
set "APP=%ROOT%"
set "PY=%ROOT%python\python.exe"
set "FAIL=0"
set "WARN=0"

echo ============================================================
echo  WT Automation - Environment Self Check
echo ============================================================
echo.

rem ---------- 1. administrator ----------
echo [1/9] Administrator privilege
net session >nul 2>&1
if errorlevel 1 (
    echo       FAIL - not elevated. The console requires administrator rights.
    set /a FAIL+=1
) else (
    echo       OK
)

rem ---------- 2. portable python ----------
echo [2/9] Portable Python
if not exist "%PY%" (
    echo       FAIL - not found: %PY%
    set /a FAIL+=1
    goto :skip_python
)
for /f "delims=" %%v in ('"%PY%" --version 2^>^&1') do set "PYVER=%%v"
echo       OK - !PYVER!

rem ---------- 3. core dependencies ----------
echo [3/9] Core dependencies
"%PY%" -c "import pywinauto,cv2,numpy,PIL,openpyxl,requests,pynput,pyautogui,psutil,comtypes" 2>nul
if errorlevel 1 (
    echo       FAIL - one or more core packages are missing
    echo       hint: run "%PY%" -c "import pywinauto" to see the exact error
    set /a FAIL+=1
) else (
    echo       OK
)

rem ---------- 4. optional Pyside6 ----------
echo [4/9] PySide6 (optional, falls back to Tk)
"%PY%" -c "import PySide6;print('      OK -',PySide6.__version__)" 2>nul
if errorlevel 1 (
    echo       WARN - PySide6 not found, Qt dialogs will fall back to Tk
    set /a WARN+=1
)

:skip_python

rem ---------- 5. sqlcmd ----------
echo [5/9] sqlcmd
set "SQLCMD="
if defined MUP_SQLCMD (
    if exist "%MUP_SQLCMD%" set "SQLCMD=%MUP_SQLCMD%"
)
if not defined SQLCMD (
    for /f "delims=" %%p in ('where sqlcmd.exe 2^>nul') do if not defined SQLCMD set "SQLCMD=%%p"
)
if not defined SQLCMD (
    echo       FAIL - sqlcmd not found (MUP_SQLCMD not set and not on PATH)
    echo       hint: install MsSqlCmdLnUtils + ODBC Driver 18, then set MUP_SQLCMD
    set /a FAIL+=1
) else (
    echo       OK - !SQLCMD!
    if not defined MUP_SQLCMD (
        echo       WARN - MUP_SQLCMD is not set; automation will rely on PATH order
        set /a WARN+=1
    )
)

rem ---------- 6. MUP installation ----------
echo [6/9] MUP installation
set "MUP="
for %%d in (C D E H) do (
    if not defined MUP if exist "%%d:\Program Files\Meteodyn\MeteodynUniverse" set "MUP=%%d:\Program Files\Meteodyn\MeteodynUniverse"
)
if not defined MUP (
    echo       FAIL - Meteodyn Universe not found on C/D/E/H
    set /a FAIL+=1
) else (
    echo       OK - !MUP!
)

rem ---------- 7. project entry ----------
echo [7/9] Project entry
if exist "%APP%\WT_Launcher.py" (
    echo       OK - %APP%\WT_Launcher.py
) else (
    echo       FAIL - WT_Launcher.py missing under %APP%
    set /a FAIL+=1
)

rem ---------- 8. LocalDB connectivity ----------
echo [8/9] LocalDB connectivity (warn only)
pushd "%APP%" >nul 2>&1
"%PY%" -c "import mup_sql;print('      OK -',mup_sql.run_sql('MUPLocalDb','SELECT DB_NAME()'))" 2>nul
if errorlevel 1 (
    echo       WARN - cannot query LocalDB. Start MUP once and re-run.
    echo       note: this is expected on a fresh machine before MUP first launch.
    set /a WARN+=1
)
popd >nul 2>&1

rem ---------- 9. write permission ----------
echo [9/9] Write permission on install directory
if not exist "%APP%\logs" mkdir "%APP%\logs" >nul 2>&1
> "%APP%\logs\.write_test" echo test 2>nul
if exist "%APP%\logs\.write_test" (
    del /q "%APP%\logs\.write_test" >nul 2>&1
    echo       OK
) else (
    echo       FAIL - cannot write under %APP%\logs
    echo       hint: do not install under Program Files; use D:\WT_Automation
    set /a FAIL+=1
)

echo.
echo ============================================================
echo  Result: %FAIL% failure^(s^), %WARN% warning^(s^)
if "%FAIL%"=="0" (
    echo  STATUS: PASS - double-click "WT Console.bat" to start.
) else (
    echo  STATUS: FAIL - fix the items above before running the tool.
)
echo ============================================================
echo.

if not "%FAIL%"=="0" (
    pause
    exit /b 1
)
exit /b 0
