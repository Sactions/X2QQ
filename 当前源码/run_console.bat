@echo off
REM Run the monitor in a visible console (for first-run test / debugging).
REM Logs go to monitor.log in this folder either way. Close this window to stop.
setlocal
cd /d "%~dp0"

echo Starting X -> QQ monitor (console mode) ...
echo.
python "%~dp0x_to_qq_monitor.py"

echo.
echo [Monitor exited] exit code = %ERRORLEVEL%
pause >nul
