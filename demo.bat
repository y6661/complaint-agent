@echo off
rem No-key demo: canned verdicts, then opens the admin page.
cd /d "%~dp0server" || exit /b 1
if not exist .venv (python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt)
echo Demo admin: http://127.0.0.1:8791/admin   token: demo-admin / demo-reviewer
start "" cmd /c "timeout /t 4 >nul & start http://127.0.0.1:8791/demo-login/admin"
.venv\Scripts\python -m tests.demo_server
