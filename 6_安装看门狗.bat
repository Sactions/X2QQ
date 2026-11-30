@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ================================================
echo  安装看门狗
echo  计划任务每分钟检查一次：监控进程还活着吗？
echo  发现挂了就自动重新拉起（日志见 watchdog.log）
echo ================================================
echo.
set "PYW="
if exist "pythonw_path.txt" set /p PYW=<pythonw_path.txt
if not defined PYW set "PYW=pythonw.exe"
echo 使用 pythonw：%PYW%
echo.
schtasks /Create /TN "X2QQ Watchdog" /TR "\"%PYW%\" \"%~dp0watchdog.py\"" /SC MINUTE /MO 1 /F
if errorlevel 1 (
  echo.
  echo [失败] 注册计划任务失败，请右键「以管理员身份运行」本脚本再试。
  pause
  exit /b 1
)
echo.
echo [OK] 看门狗已安装（任务名：X2QQ Watchdog，每分钟检查一次）
echo      立即触发一次：schtasks /Run /TN "X2QQ Watchdog"
echo      日志文件：watchdog.log
pause
