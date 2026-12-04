@echo off
rem Usage: eval.bat samples.jsonl --name RUN [--limit 50] [--workers 8] [--resume] [--replay data/eval/runs/OLD/results.jsonl]
rem Results: server/data/eval/runs/RUN/ and the evaluation tab of the admin page.
set "SAMPLES=%~f1"
set "SERVER=%~dp0server"
if not exist "%SERVER%\app" (echo Cannot find %SERVER% & exit /b 1)
cd /d "%SERVER%"
if not exist .venv (python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt)
shift
.venv\Scripts\python -m tests.eval_samples "%SAMPLES%" %1 %2 %3 %4 %5 %6 %7 %8
