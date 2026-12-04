@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   测试推送：只发给「测试用账号」，其他人收不到
echo ============================================================
echo.
echo   默认发每位博主最新 1 条（带译文和配图）。
echo.

python test_push.py %*
if errorlevel 1 (
    echo.
    echo [提示] 如果提示找不到 test_only 接收者，请检查 config.json
    echo        里那个测试账号的 target 是否有 "test_only": true
)

echo.
pause
