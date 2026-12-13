@echo off
REM Builds IkemenGOUpdater.exe with PyInstaller (needs Python 3.10+ from python.org on Windows)
cd /d "%~dp0"
python -m pip install --upgrade pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name IkemenGOUpdater ^
  --icon ikemen_updater.ico ^
  --add-data "ikemen_updater.ico;." ^
  --version-file version_info.txt ^
  ikemen_updater.py
echo.
echo Done. Your exe is in the "dist" folder.
pause
