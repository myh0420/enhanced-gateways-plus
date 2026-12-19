@echo off
setlocal
title Desktop Monitor Launcher - opens %EG_PANEL_PORT% app window
set "BASE=%~dp0"
set "CPBAT=%BASE%run-cp.bat"

rem ===== Enhanced: ports from config/enhanced-config.json =====
python "%~dp0../core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_PANEL_PORT set "EG_PANEL_PORT=8897"
if not defined EG_LLM_PORT set "EG_LLM_PORT=8797"
if not defined EG_IMAGE_PORT set "EG_IMAGE_PORT=8798"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"
set "URL=http://127.0.0.1:%EG_PANEL_PORT%"
set "EDGE=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

echo [i] Ensuring control panel (%EG_PANEL_PORT%) is up ...
rem NOTE(2026-12-19): This used to fall back to `schtasks /run GatewaysControlPanel`.
rem That task still pointed at the OLD project (E:\mayuh\AI\gateways\control-panel),
rem so it brought up the legacy panel on :8899 (the 8787/8788/8789 era) whose three
rem gateways all show offline -- easy to mistake for "everything is down".
rem Keep this file 100% ASCII; only start OUR panel below (%EG_PANEL_PORT%).
powershell -NoProfile -Command "if(-not (Test-NetConnection -ComputerName 127.0.0.1 -Port %EG_PANEL_PORT% -WarningAction SilentlyContinue).TcpTestSucceeded){ Start-Process -FilePath '%CPBAT%' -WindowStyle Hidden ; Start-Sleep -Seconds 2 }"

echo [i] Waiting for monitor page (max 20s) ...
powershell -NoProfile -Command "$n=0; while($n -lt 20 -and -not (Test-NetConnection -ComputerName 127.0.0.1 -Port %EG_PANEL_PORT% -WarningAction SilentlyContinue).TcpTestSucceeded){ Start-Sleep -Seconds 1; $n++ }"

echo [i] Opening Gateway Monitor desktop window ...
start "" "%EDGE%" --app=%URL% --window-size=1320,860

echo [i] Launcher finished. This window will now close (monitor runs on its own).
exit
