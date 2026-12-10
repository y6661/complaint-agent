@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set PYTHONIOENCODING=utf-8
echo == Preview (no model call, free)
python -m b_core examples\b_core\harass.json --dry-run || goto :end
echo.
if not exist .env (
  echo To run with a real model, copy .env.example to .env and fill in LLM_API_KEY, then run this again.
  goto :end
)
echo == Real run: 2 example cases, about 0.01 yuan each
python -m b_core examples\b_core\harass.json --env .env --out report-harass.json
python -m b_core examples\b_core\mismatch.json --env .env --out report-mismatch.json
:end
set "B_EXIT=%ERRORLEVEL%"
pause
exit /b %B_EXIT%
