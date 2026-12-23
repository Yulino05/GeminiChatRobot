@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

REM ================= 版本与路径配置 =================
REM 以后升级到 Robot_v0.2 时，只需改这一行文件夹名即可
set "ROBOT_DIR=%~dp0Robot_v0.1"
set "NAPCAT_SCRIPT=%~dp0NapCat\start_napcat.bat"
REM ==================================================

echo ==================================================
echo   GeminiChatRobot 一键启动 (NapCat + 及其猫)
echo ==================================================
echo.

REM 1. 检测 NapCat 是否已在运行（默认 WebUI 端口 6099）
netstat -ano | findstr ":6099 " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [1/2] 检测到 NapCat 已在运行（端口 6099），跳过重复启动。
) else (
    if not exist "%NAPCAT_SCRIPT%" (
        echo [错误] 找不到 NapCat 启动脚本: "%NAPCAT_SCRIPT%"
        pause
        exit /b 1
    )
    echo [1/2] 正在新窗口启动 NapCat 协议端...
    start "NapCatQQ" cmd /c ""%NAPCAT_SCRIPT%""
    echo       等待 5 秒让 NapCat 完成初始化（若需扫码请切到 NapCat 窗口）...
    timeout /t 5 /nobreak >nul
)

echo.
echo [2/2] 正在启动机器人版本目录: "%ROBOT_DIR%"
echo.

if not exist "%ROBOT_DIR%\start_robot.bat" (
    echo [错误] 找不到机器人启动脚本: "%ROBOT_DIR%\start_robot.bat"
    pause
    exit /b 1
)

call "%ROBOT_DIR%\start_robot.bat"
