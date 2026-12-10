@echo off
rem A+B: start the normal service with the B investigation agent running in shadow mode.
rem A still decides every case; B investigates the same cases afterwards and its conclusions are only
rem recorded (table agent_b_shadow, admin API /admin/api/agent-b/shadow) for comparison. B costs extra model calls.
set AGENT_B_SHADOW=1
call "%~dp0start.bat"
