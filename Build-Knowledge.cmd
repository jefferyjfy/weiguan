@echo off
setlocal
cd /d "%~dp0"
set "DOCS=%~1"
if not defined DOCS set "DOCS=examples\knowledge"
echo Building a new active knowledge index from "%DOCS%".
".venv\Scripts\python.exe" -m guanwei.ingestion.build_index "%DOCS%\."
if errorlevel 1 goto failed
echo Ready. Open http://127.0.0.1:8000/knowledge after starting Guanwei.
pause
exit /b 0
:failed
echo Build failed. Previous active index unchanged.
pause
exit /b 1
