@echo off
cd /d "%~dp0"
title Guanwei Agent
if not exist ".venv\Scripts\python.exe" (
    echo Project Python environment is missing.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m guanwei.main %*
if errorlevel 1 pause
