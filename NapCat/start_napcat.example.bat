@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1

REM 机器人小号 QQ（用于快速自动登录；留空则每次扫码登录）
set "BOT_QQ="
set "NAPCAT_DIR=%~dp0NapCat.Shell.Windows.OneKey\NapCat.52230.Shell"

if not exist "%NAPCAT_DIR%\NapCatWinBootMain.exe" (
    echo [错误] 找不到 NapCatWinBootMain.exe: "%NAPCAT_DIR%"
    pause
    exit /b 1
)
if not exist "%NAPCAT_DIR%\QQ.exe" (
    echo [错误] 找不到内置 QQ.exe: "%NAPCAT_DIR%"
    pause
    exit /b 1
)

cd /d "%NAPCAT_DIR%" || exit /b 1
set "NAPCAT_PATCH_PACKAGE=%NAPCAT_DIR%\qqnt.json"
set "NAPCAT_LOAD_PATH=%NAPCAT_DIR%\loadNapCat.js"
set "NAPCAT_INJECT_PATH=%NAPCAT_DIR%\NapCatWinBootHook.dll"
set "NAPCAT_LAUNCHER_PATH=%NAPCAT_DIR%\NapCatWinBootMain.exe"
set "NAPCAT_MAIN_PATH=%NAPCAT_DIR%\napcat.mjs"

if "%BOT_QQ%"=="" (
    "%NAPCAT_LAUNCHER_PATH%" "%NAPCAT_DIR%\QQ.exe" "%NAPCAT_INJECT_PATH%"
) else (
    "%NAPCAT_LAUNCHER_PATH%" "%NAPCAT_DIR%\QQ.exe" "%NAPCAT_INJECT_PATH%" -q %BOT_QQ%
)

pause
