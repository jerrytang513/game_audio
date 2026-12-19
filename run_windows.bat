@echo off
chcp 65001 >nul
setlocal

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

echo [2/3] 检查并安装依赖...
pip install -q -r requirements.txt
if errorlevel 1 (
    echo 依赖安装失败，请检查网络连接。
    pause
    exit /b 1
)

echo [3/3] 启动《维多利亚 3》Helium 语音助手...
python main.py %*

if errorlevel 1 (
    echo.
    echo 程序异常退出，按任意键关闭...
    pause
)
