@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" sam.py %*
pause
