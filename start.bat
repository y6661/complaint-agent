@echo off
cd /d "%~dp0server" || exit /b 1
if not exist .venv (python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt)
echo Admin: http://127.0.0.1:8790/admin
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8790
