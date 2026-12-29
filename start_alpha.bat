@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

set "ROBOT_DIR=%~dp0ChatRobot"
set "NAPCAT_SCRIPT=%~dp0NapCat\start_napcat.bat"
set "PANEL_PORT=8765"

set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=C:\Program Files\Python313\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

set "PYTHONW_EXE=%PYTHON_EXE%"
for %%i in ("%PYTHON_EXE%") do if exist "%%~dpipythonw.exe" set "PYTHONW_EXE=%%~dpipythonw.exe"

echo ==================================================
echo   MUAI Local Alpha 一键后台启动
echo   NapCat + 无黑框常驻 Supervisor + 星光控制面板
echo ==================================================
echo.

netstat -ano | findstr /C:":6099 " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 goto napcat_running
if not exist "%NAPCAT_SCRIPT%" goto napcat_missing
echo [1/3] 正在后台静默启动 NapCat 协议端（无黑框，如需扫码请访问 http://127.0.0.1:6099/webui）...
powershell -NoProfile -WindowStyle Hidden -Command "Start-Process -FilePath 'cmd.exe' -ArgumentList '/c','\"\"%NAPCAT_SCRIPT%\"\"' -WorkingDirectory '%~dp0NapCat' -WindowStyle Hidden"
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
echo [3/3] 正在准备星光控制面板 http://127.0.0.1:%PANEL_PORT% ...
netstat -ano | findstr /C:"127.0.0.1:%PANEL_PORT% " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 goto open_browser
start "" "%PYTHONW_EXE%" "%ROBOT_DIR%\tools\alpha_panel\server.py" --project-root "%ROBOT_DIR%" --port %PANEL_PORT%
timeout /t 1 /nobreak >nul

:open_browser
start "" "http://127.0.0.1:%PANEL_PORT%"
echo.
echo ==================================================
echo   启动完成！本窗口可以随时关闭，MUAI 将继续在后台运行。
echo   优雅停止机器人：python ChatRobot\tools\muai_launcher.py stop
echo ==================================================
timeout /t 3 /nobreak >nul
exit /b 0

:supervisor_failed
echo.
echo [错误] Supervisor 启动失败，请查看上方输出或 ChatRobot\logs\supervisor_boot.log。
pause
exit /b 1
