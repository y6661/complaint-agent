@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set PYTHONIOENCODING=utf-8
python -m research.plan_b --cognitive-demo
set "PLAN_B_EXIT=%ERRORLEVEL%"
pause
exit /b %PLAN_B_EXIT%
