@echo off
REM Stop the background monitor started by start_hidden.vbs (python.exe / pythonw.exe running x_to_qq_monitor.py).
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*x_to_qq_monitor.py*' }; if (-not $p) { Write-Host '[INFO] No running X->QQ monitor process found.' } else { foreach ($x in $p) { Write-Host ('[STOP] PID ' + $x.ProcessId); Stop-Process -Id $x.ProcessId -Force } ; Write-Host '[OK] Monitor stopped.' }"
echo.
pause >nul
