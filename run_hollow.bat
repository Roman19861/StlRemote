@echo off
chcp 65001 >nul
python -u "%~dp0pipeline.py"
echo.
echo Готово! Результаты и превью в папке output\
pause
