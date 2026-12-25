@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

REM Python 解释器路径（优先使用系统 Python 3.13，回退到 py -3.13 或 PATH 中的 python）
set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=C:\Program Files\Python313\python.exe"
if not exist "%PYTHON_EXE%" (
    py -3.13 -c "import sys; print(sys.executable)" > "%TEMP%\chatrobot_py313.txt" 2>nul
    if exist "%TEMP%\chatrobot_py313.txt" (
        set /p PYTHON_EXE=<"%TEMP%\chatrobot_py313.txt"
        del /q "%TEMP%\chatrobot_py313.txt" >nul 2>&1
    )
)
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
