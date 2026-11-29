@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   设置开机自启（静默，无黑框）
echo ============================================================
echo   会在当前用户的「启动」文件夹里创建一个快捷方式，
echo   登录 Windows 后自动拉起 SnowLuma（如已配置路径）与监控。
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_autostart.ps1"

echo.
echo   想立刻启动而不等重启：双击 start_boot.vbs
echo.
pause
