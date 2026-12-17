@echo off
chcp 65001 >nul
cd /d %~dp0
if "%~1"=="" (
  python syncplay.py
) else (
  python syncplay.py --dir "%~1"
)
pause
