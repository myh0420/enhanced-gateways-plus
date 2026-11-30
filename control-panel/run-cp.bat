@echo off
title Enhanced Control Panel - port %EG_PANEL_PORT% - monitor backend
cd /d "%~dp0"

rem ===== Enhanced: ports from config/enhanced-config.json =====
python "%~dp0../core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_PANEL_PORT set "EG_PANEL_PORT=8897"
if not defined EG_LLM_PORT set "EG_LLM_PORT=8797"
if not defined EG_IMAGE_PORT set "EG_IMAGE_PORT=8798"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"
echo ================================================================
echo   Gateway Control Panel  (monitor / desktop-monitor backend)
echo   Port : %EG_PANEL_PORT%
echo   Role : aggregates LLM(%EG_LLM_PORT%)/Image(%EG_IMAGE_PORT%)/Video(%EG_VIDEO_PORT%)/TTS(%EG_TTS_PORT%) status
echo   Log  : control-panel.log
echo   Stop : click Stop on panel, or close this window (kills %EG_PANEL_PORT%)
echo ================================================================
python -u server.py >> control-panel.log 2>&1
