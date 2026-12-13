@echo off
rem Double-click to check that every printer is reachable. Read-only: never starts or changes anything.
cd /d "%~dp0"
".venv\Scripts\python.exe" server.py --check
pause
