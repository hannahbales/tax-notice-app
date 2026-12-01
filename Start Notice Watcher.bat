@echo off
title TTI Notice Watcher - keep this window open
cd /d "%~dp0"
echo Starting the TTI Notice Watcher...
echo Keep this window open. Close it (or press Ctrl+C) to stop the watcher.
echo.
".venv\Scripts\python.exe" src\intake_watcher.py
echo.
echo The watcher has stopped. Press any key to close this window.
pause >nul
