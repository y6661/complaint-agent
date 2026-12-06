@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist server\.venv\Scripts\python.exe (
  python -m venv server\.venv || exit /b 1
  server\.venv\Scripts\python.exe -m pip install -r server\requirements.txt -c server\requirements-core-lock.txt || exit /b 1
)
echo Admin and Risk Event Center: http://127.0.0.1:8790/admin
server\.venv\Scripts\python.exe -m uvicorn server.app.main:app --host 127.0.0.1 --port 8790
exit /b %ERRORLEVEL%
