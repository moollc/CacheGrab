@echo off
cd /d "%~dp0"
set PORT=9877
if defined CACHEGRAB_PORT set PORT=%CACHEGRAB_PORT%
start "CacheGrab" python server.py --host 127.0.0.1 --port %PORT% --no-scan-on-start
timeout /t 1 >nul
start http://127.0.0.1:%PORT%/
echo CacheGrab started on http://127.0.0.1:%PORT%/
