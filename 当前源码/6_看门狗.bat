@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   看门狗（安装 / 卸载）    计划任务：X2QQ Watchdog
echo ============================================================
echo   1 = 安装（每分钟检查一次，监控进程挂了就自动拉起）
echo   2 = 卸载（删除该计划任务）
echo.
echo   提示：安装需要管理员权限，请右键「以管理员身份运行」本脚本。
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
set "PYW="
if exist "pythonw_path.txt" set /p PYW=<pythonw_path.txt
if not defined PYW set "PYW=pythonw.exe"
echo 使用 pythonw：%PYW%
schtasks /Create /TN "X2QQ Watchdog" /TR "\"%PYW%\" \"%~dp0watchdog.py\"" /SC MINUTE /MO 1 /F
if errorlevel 1 (
  echo.
  echo [失败] 注册计划任务失败，请右键「以管理员身份运行」本脚本再试。
  pause
  exit /b 1
)
echo.
echo [OK] 看门狗已安装（任务名：X2QQ Watchdog，每分钟检查一次）
echo      日志：watchdog.log
pause
exit /b 0

:remove
echo.
schtasks /Delete /TN "X2QQ Watchdog" /F
if errorlevel 1 (
  echo [提示] 删除失败，可能本来就没安装。
) else (
  echo [OK] 看门狗已卸载。
)
pause
exit /b 0
