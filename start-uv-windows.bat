@echo off
chcp 65001 >nul
cd /d %~dp0
if "%~1"=="" (
  uv run syncplay.py
) else (
  uv run syncplay.py --dir "%~1"
)
pause
