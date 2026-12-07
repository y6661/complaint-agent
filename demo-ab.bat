@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist server\.venv\Scripts\python.exe (
  python -m venv server\.venv || exit /b 1
  server\.venv\Scripts\python.exe -m pip install -r server\requirements.txt -c server\requirements-core-lock.txt || exit /b 1
)
set PYTHONIOENCODING=utf-8
echo Running signed A-B-A demo with offline cognitive feedback.
server\.venv\Scripts\python.exe -m server.tools.plan_ab_demo
set "PLAN_AB_EXIT=%ERRORLEVEL%"
pause
exit /b %PLAN_AB_EXIT%
