@echo off
REM Builds a single portable PrinterHub.exe, with ffmpeg inside for the Bambu X1/H2 camera.
REM Run this on Windows 10 or 11 with Python 3.9+ installed.
cd /d "%~dp0"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller==6.22.3 || goto :fail

if not exist ffmpeg.exe (
  echo Downloading ffmpeg ^(LGPL build^)...
  curl -L -o ffmpeg.zip https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-lgpl.zip || goto :fail
  if exist ffmpeg-dl rmdir /s /q ffmpeg-dl
  mkdir ffmpeg-dl
  tar -xf ffmpeg.zip -C ffmpeg-dl || goto :fail
  for /r ffmpeg-dl %%f in (ffmpeg.exe) do if exist "%%f" copy /y "%%f" ffmpeg.exe >nul
  for /r ffmpeg-dl %%f in (LICENSE.txt) do if exist "%%f" copy /y "%%f" FFMPEG_LICENSE.txt >nul
)
if not exist ffmpeg.exe goto :fail
if not exist FFMPEG_LICENSE.txt echo FFmpeg (LGPL build) from https://github.com/BtbN/FFmpeg-Builds - source code: https://ffmpeg.org> FFMPEG_LICENSE.txt
certutil -hashfile ffmpeg.zip SHA256 2>nul

python tools\make_version_info.py || goto :fail
python -m PyInstaller --onefile --noconsole --name PrinterHub --version-file file_version_info.txt --add-data "index.html;." --add-data "VERSION;." --add-binary "ffmpeg.exe;." --add-data "FFMPEG_LICENSE.txt;." --add-data "THIRD_PARTY_NOTICES.md;." --hidden-import paho.mqtt.client server.py || goto :fail
echo.
echo Done. Your portable app is dist\PrinterHub.exe
certutil -hashfile dist\PrinterHub.exe SHA256
pause
exit /b 0

:fail
echo.
echo The build failed. Copy the error above and send it over.
pause
exit /b 1
