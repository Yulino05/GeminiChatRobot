@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

set "ROBOT_DIR=%~dp0ChatRobot"
set "NAPCAT_DIR=%~dp0NapCat"
set "NAPCAT_SCRIPT=%~dp0NapCat\start_napcat.bat"
set "DESKTOP_RELEASE_EXE=%~dp0Desktop\src-tauri\target\release\muai-desktop.exe"
set "DESKTOP_DEBUG_EXE=%~dp0Desktop\src-tauri\target\debug\muai-desktop.exe"
set "DESKTOP_EXE="

set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=C:\Program Files\Python313\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

echo ==================================================
echo   MUAI Local Alpha 一键后台启动
echo   NapCat + 无黑框常驻 Supervisor + Desktop 桌宠
echo ==================================================
echo.

netstat -ano | findstr /C:":6099 " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 goto napcat_running
if not exist "%NAPCAT_SCRIPT%" goto napcat_missing
echo [1/3] 正在后台静默启动 NapCat 协议端（无黑框，如需扫码请访问 http://127.0.0.1:6099/webui）...
powershell -NoProfile -WindowStyle Hidden -Command "Start-Process -FilePath $env:NAPCAT_SCRIPT -WorkingDirectory $env:NAPCAT_DIR -WindowStyle Hidden"
echo       等待 5 秒让 NapCat 完成初始化...
timeout /t 5 /nobreak >nul
goto start_supervisor

:napcat_running
echo [1/3] 检测到 NapCat 已在运行（端口 6099），跳过重复启动。
goto start_supervisor

:napcat_missing
echo [1/3] 未找到 NapCat 启动脚本，跳过 NapCat 启动。

:start_supervisor
echo.
echo [2/3] 正在无黑框启动 Supervisor 并拉起 MUAI...
"%PYTHON_EXE%" "%ROBOT_DIR%\tools\muai_launcher.py" start --project-root "%ROBOT_DIR%"
if errorlevel 1 goto supervisor_failed

echo.
if exist "%DESKTOP_RELEASE_EXE%" set "DESKTOP_EXE=%DESKTOP_RELEASE_EXE%"
if not defined DESKTOP_EXE if exist "%DESKTOP_DEBUG_EXE%" set "DESKTOP_EXE=%DESKTOP_DEBUG_EXE%"
if not defined DESKTOP_EXE goto desktop_not_built

tasklist /FI "IMAGENAME eq muai-desktop.exe" 2>nul | find /I "muai-desktop.exe" >nul
if not errorlevel 1 goto desktop_running

echo [3/3] 正在后台启动 MUAI Desktop 桌宠陪伴端...
start "" "%DESKTOP_EXE%"
goto finish

:desktop_running
echo [3/3] 检测到 MUAI Desktop 桌宠已在运行，跳过重复启动。
goto finish

:desktop_not_built
echo [3/3] 未找到已构建的 MUAI Desktop 桌宠（release/debug 均不存在），已跳过自动拉起。
echo       MUAI 后台核心与 Supervisor 已在正常运行；如需启动或构建桌宠，请执行：
echo         开发启动：npm.cmd --prefix Desktop run build ^&^& cargo run --manifest-path Desktop\src-tauri\Cargo.toml
echo         正式构建：npm.cmd --prefix Desktop run build ^&^& cargo build --manifest-path Desktop\src-tauri\Cargo.toml --release

:finish
echo.
echo ==================================================
echo   启动完成！关闭本窗口或 Desktop 桌宠不会停止后台 MUAI 核心。
echo   一键安全关闭全部服务：运行 stop_alpha.bat
echo   仅优雅停止机器人核心：python ChatRobot\tools\muai_launcher.py stop
echo ==================================================
timeout /t 3 /nobreak >nul
exit /b 0

:supervisor_failed
echo.
echo [错误] Supervisor 启动失败，请查看上方输出或 ChatRobot\logs\supervisor_boot.log。
pause
exit /b 1
