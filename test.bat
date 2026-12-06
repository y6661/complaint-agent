@echo off
rem Run all test suites (no model calls).
cd /d "%~dp0server" || exit /b 1
if not exist .venv (python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt)
set PYTHONIOENCODING=utf-8
set SCHEDULER_ENABLED=0
for %%t in (test_v1 test_rules_v02 test_pipeline test_flow test_batch1_security test_batch2_data test_batch3_governance test_batch4_strategy test_batch5_models test_batch6_execution test_batch7_ops test_batch8_decisions test_v21_platform test_v21_demo test_v21_setup test_v21_deploy) do (
  echo == %%t
  .venv\Scripts\python -m tests.%%t || exit /b 1
)
echo All suites passed.
