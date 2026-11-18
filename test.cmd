@echo off
cd /d "%~dp0"
python -m unittest discover -s tests -v
if errorlevel 1 exit /b 1
python tests/process_acceptance.py
if errorlevel 1 exit /b 1
where node >nul 2>nul
if not errorlevel 1 (
    node --check static/app.js
    if errorlevel 1 exit /b 1
    node --check static/connections.js
    if errorlevel 1 exit /b 1
    node --check static/wechat.js
)
