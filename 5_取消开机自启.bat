@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   取消开机自启
echo ============================================================
echo   只删除「启动」文件夹里的快捷方式，不会动任何程序文件。
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_autostart.ps1" -Remove

echo.
pause
