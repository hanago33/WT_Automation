@echo off
rem ---------------------------------------------------------------------------
rem  build_host.bat - reproducible build of MupSendHost.exe
rem
rem  The host is a reflection host: it needs no compile time reference to the
rem  MUP assemblies. Only the .NET 4.0 class library assemblies are referenced.
rem  Source must stay compatible with C# 5 (no interpolated strings, no ?. etc.).
rem ---------------------------------------------------------------------------
setlocal enabledelayedexpansion

set "SRC_DIR=%~dp0"
set "OUT_DIR=%SRC_DIR%bin"
set "EXE=%OUT_DIR%\MupSendHost.exe"

set "CSC=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%CSC%" (
  echo [build_host] ERROR: no .NET 4.0 csc.exe found
  exit /b 1
)

if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"

echo [build_host] compiler: %CSC%
echo [build_host] output  : %EXE%

"%CSC%" /nologo /target:exe /optimize+ /platform:anycpu /warn:1 /nowarn:1591,0169,0414,0649 /r:System.dll /r:System.Data.dll /r:System.Core.dll /out:"%EXE%" "%SRC_DIR%MupSendHost.cs"

if errorlevel 1 (
  echo [build_host] FAILED
  exit /b 1
)

echo [build_host] OK
exit /b 0
