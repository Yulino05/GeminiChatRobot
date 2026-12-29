@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

set "ROBOT_DIR=%~dp0ChatRobot"
set "NAPCAT_DIR=%~dp0NapCat\"
set "PANEL_PORT=8765"
set "NAPCAT_PORT=6099"

set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=C:\Program Files\Python313\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

echo ==================================================
echo   MUAI Local Alpha 一键全部关闭
echo   关闭顺序：控制面板 -^> MUAI+Supervisor -^> NapCat
echo ==================================================
echo.

echo [1/3] 正在停止「星光陪伴」本机控制面板（端口 %PANEL_PORT%，先停止前端轮询）...
powershell -NoProfile -Command "$conns = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort %PANEL_PORT% -State Listen -ErrorAction SilentlyContinue; if ($conns) { $conns | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }; Write-Output '      控制面板已停止。' } else { Write-Output '      控制面板未在运行，跳过。' }"

echo.
echo [2/3] 正在优雅停止 MUAI 机器人与 Supervisor（等待安全断开连接并保存记忆）...
"%PYTHON_EXE%" "%ROBOT_DIR%\tools\muai_launcher.py" stop --project-root "%ROBOT_DIR%"

echo.
echo [3/3] 正在停止后台 NapCat 协议端（端口 %NAPCAT_PORT%）...
powershell -NoProfile -Command "$dir = [System.IO.Path]::GetFullPath($env:NAPCAT_DIR); $pids = New-Object System.Collections.Generic.HashSet[int]; Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($dir, [System.StringComparison]::OrdinalIgnoreCase) } | ForEach-Object { [void]$pids.Add([int]$_.ProcessId) }; Get-NetTCPConnection -LocalPort %NAPCAT_PORT% -State Listen -ErrorAction SilentlyContinue | ForEach-Object { [void]$pids.Add([int]$_.OwningProcess) }; if ($pids.Count -gt 0) { $pids | ForEach-Object { & taskkill /PID $_ /T /F 2>&1 | Out-Null }; Write-Output ('      NapCat 已停止（共结束 ' + $pids.Count + ' 个进程）。') } else { Write-Output '      NapCat 未在运行，跳过。' }"

echo.
echo ==================================================
echo   全部服务已按安全顺序关闭。
echo ==================================================
timeout /t 3 /nobreak >nul
exit /b 0
