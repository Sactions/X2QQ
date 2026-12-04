@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   X -^> QQ 推送   第二步：配置向导
echo ============================================================
echo   按提示填写 X 登录 cookie（或 API Token）、监控名单、接收 QQ 号、SnowLuma 地址等。
echo   方括号里是默认值，直接回车即可。
echo.
echo   注意：向导会重写 config.json。已经配好的话，建议先把 config.json 复制一份备份；
echo         选「不同接收者订阅不同博主」时，原有的 @ 规则（mentions）和
echo         include_all_users 设置不会保留。
echo.

python setup_wizard.py

echo.
echo   向导结束。下一步：双击 3_试运行.bat
echo.
pause
