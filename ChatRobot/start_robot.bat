@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

REM Python 解释器路径（优先使用本地 .venv，其次使用系统 Python 3.9，最后回退到 PATH 中的 python）
set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=C:\Users\29916\AppData\Local\Programs\Python\Python39\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

set "BOT_VERSION=ChatRobot"
for /f "usebackq delims=" %%v in (`""%PYTHON_EXE%" "%~dp0src\core\changelog_tool.py" version" 2^>nul`) do set "BOT_VERSION=%%v"

echo ==================================================
echo   GeminiChatRobot · 及其猫 (%BOT_VERSION%) 启动中...
echo   （按 Ctrl+C 可安全停止机器人并保存记忆）
echo   （内置单实例锁：若已运行则自动阻止重复双开）
echo ==================================================
echo.

"%PYTHON_EXE%" "%~dp0src\main.py"

echo.
echo [提示] 机器人主程序已退出。
pause
