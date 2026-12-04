@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   开机自启（设置 / 取消）
echo ============================================================
echo   1 = 设置开机自启（在启动文件夹创建 X2QQ 自启.lnk）
echo   2 = 取消开机自启（只删快捷方式，不动程序文件）
echo.
set "choice="
set /p "choice=请输入 1 或 2，然后回车："
if "%choice%"=="1" goto install
if "%choice%"=="2" goto remove
echo.
echo [提示] 输入无效，已退出。
pause
exit /b 1

:install
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_autostart.ps1"
echo.
echo   想立刻启动而不等重启：双击 start_boot.vbs
pause
exit /b 0

:remove
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_autostart.ps1" -Remove
echo.
pause
exit /b 0
