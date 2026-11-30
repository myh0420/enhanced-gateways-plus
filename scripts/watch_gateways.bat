@echo off
chcp 65001 >nul
title Gateway Monitor (%EG_LLM_PORT% / %EG_IMAGE_PORT% / %EG_VIDEO_PORT% / %EG_TTS_PORT%)
cd /d "%~dp0..\"

rem ===== Enhanced: single source of truth for ports =====
python "%~dp0..\core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_LLM_PORT set "EG_LLM_PORT=8797"
if not defined EG_IMAGE_PORT set "EG_IMAGE_PORT=8798"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"
if not defined EG_TTS_PORT set "EG_TTS_PORT=8796"
if not defined EG_PANEL_PORT set "EG_PANEL_PORT=8897"
set PYTHONIOENCODING=utf-8
REM watch_gateways.py refreshes itself every 5 seconds; this bat just launches it
python "%~dp0..\tools\watch_gateways.py"
pause
