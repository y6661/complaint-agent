@echo off
rem No-key demo (DEMO_MODE=1): canned answers and verdicts, no model calls, separate data dir (server\data-demo).
cd /d "%~dp0server" || exit /b 1
if not exist .venv (python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt)
set DEMO_MODE=1
set APP_ENV=development
echo Demo admin: http://127.0.0.1:8791/admin   password: demo-admin / demo-reviewer   info: http://127.0.0.1:8791/demo
start "" cmd /c "timeout /t 4 >nul & start http://127.0.0.1:8791/demo-login/admin"
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8791
