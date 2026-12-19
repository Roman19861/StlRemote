@echo off
chcp 65001 >nul
python -u "%~dp0server.py"
pause
