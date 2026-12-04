@echo off
REM Install dependencies for x_to_qq_monitor.py, then run the self-check.
setlocal
cd /d "%~dp0"

echo [1/4] Python version:
python --version
if errorlevel 1 (
  echo [ERROR] 'python' not found in PATH. Install Python 3.10+ and enable "Add python.exe to PATH".
  pause
  exit /b 1
)

echo.
echo [2/4] Installing httpx from requirements.txt ...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] pip install failed. Check network / proxy settings.
  pause
  exit /b 1
)

echo.
echo [3/4] Installing gallery-dl and yt-dlp ...
python -m pip install -U gallery-dl yt-dlp
if errorlevel 1 (
  echo [WARN] gallery-dl / yt-dlp install failed. Cookie mode requires gallery-dl.
)

echo.
echo [4/4] Running healthcheck.py ...
python healthcheck.py

echo.
echo Done. Press any key to close this window.
pause >nul
