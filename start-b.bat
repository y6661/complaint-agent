@echo off
rem B edition from source: the B investigation agent decides cases. A stays available as a fallback and can be
rem switched back on the admin onboarding page. Punishments still need human confirmation.
set AGENT_PRIMARY=b
call "%~dp0start.bat"
