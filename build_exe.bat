@echo off
REM Builds a single portable PrinterHub.exe. Run this on Windows with Python 3.9+ installed.
cd /d "%~dp0"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller==6.22.3
python -m PyInstaller --onefile --name PrinterHub --add-data "index.html;." --hidden-import paho.mqtt.client server.py
echo.
echo Done. Your portable app is dist\PrinterHub.exe
pause
