@echo off
title Start-Core-Gateways
setlocal
set "ROOT=%~dp0..\"

rem ===== Enhanced: single source of truth for ports =====
python "%~dp0..\core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_LLM_PORT set "EG_LLM_PORT=8797"
if not defined EG_IMAGE_PORT set "EG_IMAGE_PORT=8798"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"
if not defined EG_TTS_PORT set "EG_TTS_PORT=8796"
if not defined EG_PANEL_PORT set "EG_PANEL_PORT=8897"
if not defined KOKORO_PORT set "KOKORO_PORT=8880"
rem local LFM3-Omni-2B llama-server (OpenAI-compatible, feeds group local-lfm3)
if not defined LFM3_PORT set "LFM3_PORT=5894"

rem ================= CORE ONLY =================
rem Starts : %EG_LLM_PORT% LLM / %EG_IMAGE_PORT% image / %EG_VIDEO_PORT% video
rem          / %EG_TTS_PORT% tts / %EG_PANEL_PORT% control panel
rem          + the desktop monitor window (Edge --app on %EG_PANEL_PORT%).
rem Keeps  : ComfyUI 8188, image adapter 8198, video adapter 8199 UNTOUCHED.
rem Use    : Start-All / Stop-All launcher bats for the full local stack.
rem
rem IMPORTANT: keep this file 100% ASCII. cmd parses .bat as GBK, so a
rem UTF-8 Chinese path inside gets mangled and `call` fails silently.
rem ONE safe start pattern: start "title" cmd /k call "full\path.bat"
rem   -> no IF(...) block wrapping a start, no nested quotes, no && in a block.
rem ==============================================

rem ---- P0: bypass the system proxy for every local hop ----
rem urllib in the gateways inherits HTTP_PROXY; the proxy port is dynamic,
rem so we use a host list instead of a hard-coded port. Child windows
rem inherit both variables.
set "NO_PROXY=127.0.0.1,localhost,::1"
set "no_proxy=127.0.0.1,localhost,::1"

echo.
echo ================================================================
echo   CORE gateways only
echo     %EG_LLM_PORT% LLM  /  %EG_IMAGE_PORT% image  /  %EG_VIDEO_PORT% video  /  %EG_TTS_PORT% tts  /  %EG_PANEL_PORT% panel
echo     %KOKORO_PORT% local Kokoro TTS (offline fallback, only if installed)
echo     %LFM3_PORT% local LFM3-Omni-2B llama-server (model: lfm3-omni-2b)
echo     + desktop monitor window
echo   ComfyUI 8188 and adapters 8198 / 8199 are NOT touched.
echo   Note: local ComfyUI model groups need those services running;
echo         use the full launcher for local image / video generation.
echo ================================================================
echo.

rem ---- local LFM3-Omni-2B llama-server (:LFM3_PORT) ----
rem Start BEFORE the LLM gateway so group local-lfm3 has its upstream ready
rem on the very first request. No keepalive loop: stop = kill the port.
call :launch %LFM3_PORT% "LFM3-Omni-2B-%LFM3_PORT%" "%ROOT%scripts\start-lfm3-omni.bat"
call :wait_port %LFM3_PORT% 14

call :launch %EG_LLM_PORT% "LLM-Gateway-%EG_LLM_PORT%" "%ROOT%llm\start-llm.bat"
call :launch %EG_IMAGE_PORT% "Image-Gateway-%EG_IMAGE_PORT%" "%ROOT%image\start-image.bat"
call :launch %EG_VIDEO_PORT% "Video-Gateway-%EG_VIDEO_PORT%" "%ROOT%video\start-video.bat"
call :launch %EG_TTS_PORT% "TTS-Gateway-%EG_TTS_PORT%" "%ROOT%tts\start-tts.bat"

rem Optional local Kokoro TTS (offline fallback): start only when installed.
rem Use goto instead of IF(...) around start - nested quotes break cmd parsing.
if not exist "%ROOT%..\kokoro-local\venv\Scripts\python.exe" goto :skip_kokoro
if not exist "%ROOT%..\kokoro-local\models\kokoro-v1.1-zh.int8.onnx" goto :skip_kokoro
call :launch %KOKORO_PORT% "Kokoro-TTS-%KOKORO_PORT%" "%ROOT%tts\start-kokoro.bat"
:skip_kokoro

call :launch %EG_PANEL_PORT% "Gateway-Control-Panel-%EG_PANEL_PORT%" "%ROOT%control-panel\run-cp.bat"

echo [i] Opening desktop monitor window (%EG_PANEL_PORT%) ...
start "Gateway-Monitor-Desktop" /min cmd /c call "%ROOT%control-panel\monitor_desktop.bat"

echo.
echo ================================================================
echo [OK] Done. Gateway windows stay OPEN to show logs/errors.
echo      Monitor: http://127.0.0.1:%EG_PANEL_PORT%
echo ================================================================
echo.
echo Press any key to close this launcher (services keep running).
pause >nul
goto :eof

rem ---- one safe launcher subroutine; flat, no parenthesised start ----
:launch
set "BUSY="
for /f "tokens=*" %%a in ('netstat -ano 2^>nul ^| findstr ":%~1" ^| findstr "LISTENING"') do set "BUSY=1"
if not defined BUSY goto :do_launch
echo [skip] port %~1 already listening - left untouched.
goto :eof
:do_launch
echo [i] starting port %~1 ...
start "%~2" cmd /k call "%~3"
ping -n 4 127.0.0.1 >nul
goto :eof

rem ---- wait until a port is LISTENING (max %2 rounds of ~2.5s) ----
rem Used for the local model: it needs ~15s to load, the gateways do not.
:wait_port
set "WPDONE="
for /l %%i in (1,1,%~2) do call :wait_once %~1
goto :eof

:wait_once
if defined WPDONE goto :eof
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":%~1" ^| findstr "LISTENING"') do set "WPDONE=1"
if not defined WPDONE ping -n 3 127.0.0.1 >nul
goto :eof
