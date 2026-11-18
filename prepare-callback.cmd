@echo off
cd /d "%~dp0"
python prepare_callback.py
if errorlevel 1 pause
