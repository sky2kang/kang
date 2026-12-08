@echo off
chcp 65001 >nul
REM 수익률·변동성 예측 연구 GUI (PyQt5 가 있는 32비트 Python 우선)
cd /d "%~dp0"
set "PY32=%LOCALAPPDATA%\Programs\Python\Python311-32\python.exe"
if exist "%PY32%" (
    "%PY32%" prediction_gui.py
) else (
    python prediction_gui.py
)
if errorlevel 1 pause
