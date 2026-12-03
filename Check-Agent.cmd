@echo off
setlocal
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"
"%PY%" -m pytest -q || exit /b 1
if not exist "node_modules\.bin\eslint.cmd" (
    call npm.cmd ci --no-audit --no-fund || exit /b 1
)
call npm.cmd run lint
exit /b %errorlevel%
