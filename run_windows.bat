@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

cd /d "%~dp0"

if not exist ".venv" (
    echo [1/3] 首次运行：正在创建 Python 虚拟环境...
    python -m venv .venv
    if errorlevel 1 (
        echo 错误：未检测到 Python 3.10+，请先安装 Python 并勾选 Add to PATH。
        pause
        exit /b 1
    )
)

call .venv\Scripts\activate.bat

echo [2/3] 检查并更新依赖...
pip install -q --prefer-binary -r requirements.txt
if errorlevel 1 (
    echo [提示] 依赖更新失败（可能离线），尝试使用已有环境直接启动...
)

echo [3/3] 启动策略游戏 AI 语音助手（维多利亚 3 / 群星 / 文明 6）...
python main.py %*

if errorlevel 1 (
    echo.
    echo 程序异常退出，按任意键关闭...
    pause
)
