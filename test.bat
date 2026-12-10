@echo off
setlocal
rem Run all test suites (no model calls).
cd /d "%~dp0server" || exit /b 1
set "TEST_PYTHON=.venv-test\Scripts\python.exe"
if not exist "%TEST_PYTHON%" (
  python -m venv .venv-test || exit /b 1
)
"%TEST_PYTHON%" -m pip install -r requirements.txt || exit /b 1
set PYTHONIOENCODING=utf-8
set SCHEDULER_ENABLED=0
for %%t in (test_v1 test_rules_v02 test_pipeline test_flow test_batch1_security test_batch2_data test_batch3_governance test_batch4_strategy test_batch5_models test_batch6_execution test_batch7_ops test_batch8_decisions test_v21_platform test_v21_demo test_v21_setup test_v21_deploy test_v22_lookup test_v221_external test_agent_b test_watch test_agent_b_primary test_onboarding test_b_core) do (
  echo == %%t
  "%TEST_PYTHON%" -m tests.%%t || exit /b 1
)
rem Plan B engine (research/plan_b) unit tests run from the repository root.
pushd .. || exit /b 1
"server\%TEST_PYTHON%" -m unittest research.plan_b.test_engine research.plan_b.test_adaptive research.plan_b.test_reasoning research.plan_b.test_cognition || (popd & exit /b 1)
popd
echo All suites passed.
