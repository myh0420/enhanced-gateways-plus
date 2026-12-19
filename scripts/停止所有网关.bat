@echo off
title Stop-All-Local-Gateways
setlocal enabledelayedexpansion

rem ===== Enhanced: single source of truth for ports =====
python "%~dp0..\core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_LLM_PORT set "EG_LLM_PORT=8797"
if not defined EG_IMAGE_PORT set "EG_IMAGE_PORT=8798"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"
if not defined EG_TTS_PORT set "EG_TTS_PORT=8796"
if not defined EG_PANEL_PORT set "EG_PANEL_PORT=8897"
if not defined KOKORO_PORT set "KOKORO_PORT=8880"
rem local LFM3-Omni-2B llama-server
if not defined LFM3_PORT set "LFM3_PORT=5894"

rem Kill whatever listens on 8198 / 8199 / %EG_LLM_PORT% / %EG_IMAGE_PORT% / %EG_VIDEO_PORT%, plus the control panel %EG_PANEL_PORT%.
rem A .stop-gateway sentinel file is written first so the keepalive bats
rem do NOT resurrect the gateways after we kill them. The bats consume
rem (delete) the sentinel themselves when they see it, so we do NOT delete
rem it here - deleting too early could race a restart loop and revive one.

echo [i] writing stop sentinels ...
for %%D in ("llm" "image" "video" "tts") do (
  if not exist "%~dp0..\%%~D\.stop-gateway" type nul > "%~dp0..\%%~D\.stop-gateway"
)
rem Kokoro keepalive lives outside the four gateway dirs; write its own sentinel
rem or it will be resurrected seconds after we kill port %KOKORO_PORT%.
if exist "%~dp0..\..\kokoro-local\venv" (
  if not exist "%~dp0..\..\kokoro-local\.stop-gateway" type nul > "%~dp0..\..\kokoro-local\.stop-gateway"
)

for %%P in (8198 8199 %EG_LLM_PORT% %EG_IMAGE_PORT% %EG_VIDEO_PORT% %EG_TTS_PORT% %KOKORO_PORT% %EG_PANEL_PORT% %LFM3_PORT%) do (
  set "FOUND="
  for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%%P" ^| findstr "LISTENING"') do (
    set "FOUND=1"
    echo [i] stopping port %%P pid %%a
    taskkill /f /pid %%a >nul 2>&1
  )
  if not defined FOUND echo [i] port %%P not listening
)

rem ---- Stop ComfyUI on port 8188 ----
set "COMFY_PID="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8188" ^| findstr "LISTENING"') do set "COMFY_PID=%%a"
if defined COMFY_PID (
    echo [i] stopping ComfyUI (port 8188, pid !COMFY_PID!)
    taskkill /f /pid !COMFY_PID! >nul 2>&1
) else (
    echo [i] ComfyUI not running on 8188
)

rem NOTE(2026-12-19): the legacy scheduled task GatewaysControlPanel (old project, :8899)
rem was deleted; this file no longer ends it. Panel stop below is by port only.

rem Close the LFM3 llama-server wrapper window: killing the port only stops
rem llama-server, the cmd /k wrapper would stay at its pause prompt.
taskkill /f /fi "WINDOWTITLE eq LFM3-Omni-2B*" >nul 2>&1

echo.
echo [OK] all gateways + control panel stopped.
echo      keepalive windows will exit on their own within seconds
echo      (they consume the stop sentinel), safe to close manually too.
ping -n 5 127.0.0.1 >nul
