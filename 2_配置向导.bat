@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   X -^> QQ 推送   第二步：配置向导
echo ============================================================
echo   按提示填写 X 登录 cookie（或 API Token）、监控名单、接收 QQ 号、SnowLuma 地址等。
echo   方括号里是默认值，直接回车即可。
echo.

python setup_wizard.py

echo.
echo   向导结束。下一步：双击 3_试运行.bat
echo.
pause
