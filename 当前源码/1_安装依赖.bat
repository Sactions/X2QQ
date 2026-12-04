@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo   X -^> QQ 推送   第一步：安装依赖
echo ============================================================
echo.

python --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 没有找到 python 命令。
    echo.
    echo   请先安装 Python 3.10 或更高版本：https://www.python.org/downloads/
    echo   安装时务必勾选 "Add python.exe to PATH"，装完重开本窗口再试。
    echo.
    pause
    exit /b 1
)

for /f "delims=" %%v in ('python --version 2^>^&1') do echo   当前 Python：%%v
echo.
echo [1/2] 安装依赖 httpx + gallery-dl + yt-dlp ...
python -m pip install --upgrade pip >nul 2>&1
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo [错误] 依赖安装失败，常见原因：
    echo   1) 网络不通：可手动执行
    echo      python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
    echo   2) 系统环境变量 HTTP_PROXY / HTTPS_PROXY 里是坏值：
    echo      到「系统属性 - 环境变量」里删掉它们再试
    echo.
    pause
    exit /b 1
)

python -m pip install -U gallery-dl yt-dlp
if errorlevel 1 (
    echo.
    echo [警告] gallery-dl / yt-dlp 安装失败。cookie 抓取需要 gallery-dl，
    echo        稍后手动补装：
    echo          python -m pip install -U gallery-dl yt-dlp -i https://pypi.tuna.tsinghua.edu.cn/simple
    echo.
)

echo.
echo [2/2] 完成。
echo.
echo   下一步：双击 2_配置向导.bat
echo.
pause
