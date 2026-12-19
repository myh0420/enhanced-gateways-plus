@echo off
title Stop-Core-Gateways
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

rem ================= CORE ONLY =================
rem Stops : %EG_LLM_PORT% LLM / %EG_IMAGE_PORT% image / %EG_VIDEO_PORT% video
rem         / %EG_TTS_PORT% tts / %EG_PANEL_PORT% control panel.
rem         The desktop monitor window is NOT force-closed: Edge reuses its
rem         main browser process for --app windows (no --app flag on the
rem         process command line), so killing by PID would also close all
rem         the user's other Edge tabs. The page simply goes offline.
rem Keeps : ComfyUI 8188, image adapter 8198, video adapter 8199 RUNNING.
rem Use   : Stop-All launcher bat to stop the full local stack.
rem
rem IMPORTANT: keep this file 100% ASCII (cmd reads .bat as GBK).
rem ==============================================

rem Write .stop-gateway sentinels FIRST, otherwise the keepalive bats
rem resurrect the four gateways right after we kill them. The bats
rem consume (delete) the sentinels themselves; do NOT delete them here.
rem "tts" MUST be in this list: start-tts.bat has the same keepalive loop.
echo [i] writing stop sentinels ...
for %%D in ("llm" "image" "video" "tts") do (
  if not exist "%~dp0..\%%~D\.stop-gateway" type nul > "%~dp0..\%%~D\.stop-gateway"
)
rem Kokoro has its own keepalive outside the four gateway dirs; without this
rem sentinel it would be resurrected seconds after we kill port %KOKORO_PORT%.
if exist "%~dp0..\..\kokoro-local\venv" (
  if not exist "%~dp0..\..\kokoro-local\.stop-gateway" type nul > "%~dp0..\..\kokoro-local\.stop-gateway"
)

for %%P in (%EG_LLM_PORT% %EG_IMAGE_PORT% %EG_VIDEO_PORT% %EG_TTS_PORT% %KOKORO_PORT% %EG_PANEL_PORT% %LFM3_PORT%) do (
  set "FOUND="
  for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%%P" ^| findstr "LISTENING"') do (
    set "FOUND=1"
    echo [i] stopping port %%P pid %%a
    taskkill /f /pid %%a >nul 2>&1
  )
  if not defined FOUND echo [i] port %%P not listening
)

rem NOTE(2026-12-19): the legacy scheduled task GatewaysControlPanel (old project, :8899)
rem was deleted; this file no longer ends it. Panel stop below is by port only.

rem Close the LFM3 llama-server wrapper window too: killing the port only ends
rem llama-server, the cmd /k wrapper would otherwise sit at its pause prompt.
taskkill /f /fi "WINDOWTITLE eq LFM3-Omni-2B*" >nul 2>&1

echo [i] Desktop monitor window: the page will show offline now.
echo     Close that window manually - this script never force-kills Edge.

echo.
echo ================================================================
echo [OK] core gateways (incl. TTS + local Kokoro) + panel stopped.
echo      Desktop monitor window left open (page offline, close manually).
echo      ComfyUI 8188 / adapters 8198,8199 were NOT touched.
echo      keepalive windows exit on their own within seconds.
echo ================================================================
ping -n 4 127.0.0.1 >nul
