@echo off
setlocal
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"
if /i "%~1"=="--check" goto check
"%PY%" -m pip install "chromadb>=1,<2"
if errorlevel 1 goto failed
:check
"%PY%" -m scripts.check_chroma
if errorlevel 1 goto failed
echo Restart Guanwei to use hybrid retrieval.
if "%~1"=="" pause
exit /b 0
:failed
echo ChromaDB setup or verification failed.
if "%~1"=="" pause
exit /b 1
