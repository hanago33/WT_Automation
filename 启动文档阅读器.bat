@echo off
chcp 65001 >nul
title WT_Automation - MUP 逆向与工程文档阅读器
setlocal
cd /d "%~dp0"

set "PYTHON="
py -3.11 --version >nul 2>nul && set "PYTHON=py -3.11"
if not defined PYTHON (
  py -3 --version >nul 2>nul && set "PYTHON=py -3"
)
if not defined PYTHON (
  python --version >nul 2>nul && set "PYTHON=python"
)

if not defined PYTHON (
  echo [ERROR] 未找到 Python。请先安装 Python 3.11+，或把 py/python 加入 PATH。
  pause
  exit /b 1
)

echo [1/2] 生成文档索引...
%PYTHON% "docs\viewer\build_data.py"
if errorlevel 1 (
  echo.
  echo [ERROR] 文档索引生成失败，请查看上面的错误信息。
  pause
  exit /b 1
)

echo [2/2] 打开阅读器...
start "" "%~dp0docs\viewer\index.html"
endlocal
