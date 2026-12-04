@echo off
cd /d "%~dp0server"
if not exist .venv (python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt)
echo 管理后台: http://127.0.0.1:8790/admin
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8790
