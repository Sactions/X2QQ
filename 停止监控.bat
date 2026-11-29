@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   停止监控
echo ============================================================
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*x_to_qq_monitor.py*' }; if (-not $p) { Write-Host '  没有正在运行的监控进程。' } else { foreach ($x in $p) { Write-Host ('  停止 PID ' + $x.ProcessId); Stop-Process -Id $x.ProcessId -Force -ErrorAction SilentlyContinue }; Write-Host '  已停止。' }"

echo.
pause
