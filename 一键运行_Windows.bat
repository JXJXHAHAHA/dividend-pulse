@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ====================================================
echo   红利低波专属择时看板 (515450 + 159307) 一键运行
echo ====================================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python，请先前往 https://www.python.org/downloads/ 下载安装 Python 3.10+
    echo        安装时务必勾选底部的 "Add Python to PATH"！
    pause
    exit /b 1
)

echo [1/3] 检查并安装所需依赖库（首次运行约需 1-2 分钟，使用清华镜像加速）...
python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --quiet

echo [2/3] 正在联网抓取最新前复权行情、国债与股息率并计算评分...
python main.py

if %errorlevel% neq 0 (
    echo.
    echo [提示] 运行过程中出现异常，请查看上方报错信息。
    pause
    exit /b 1
)

echo [3/3] 正在自动打开你的专属 Bento 卡片网页...
start "" "docs\index.html"
echo.
echo 完成！窗口可随时关闭。
pause
