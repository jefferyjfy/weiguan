@echo off
setlocal
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"
"%PY%" -m pip install "langgraph>=1,<2"
if errorlevel 1 goto failed
"%PY%" -c "from langgraph.graph import StateGraph; from importlib.metadata import version; print('LangGraph', version('langgraph'))"
if errorlevel 1 goto failed
"%PY%" -m unittest tests.test_agent_app
if errorlevel 1 goto failed
echo LangGraph installed and project tests passed.
pause
exit /b 0
:failed
echo LangGraph setup or verification failed. See output above.
pause
exit /b 1
