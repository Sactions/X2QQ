@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在卸载看门狗（计划任务 X2QQ Watchdog）...
schtasks /Delete /TN "X2QQ Watchdog" /F
if errorlevel 1 (
  echo [提示] 删除失败，可能本来就没安装。
) else (
  echo [OK] 看门狗已卸载。
)
pause
