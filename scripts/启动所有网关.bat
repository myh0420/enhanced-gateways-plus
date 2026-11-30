@echo off
title Start-All-Local-Gateways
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

rem Ports: 8188 ComfyUI / 8198 image adapter / 8199 video adapter
rem        %EG_LLM_PORT% LLM / %EG_IMAGE_PORT% image / %EG_VIDEO_PORT% video / %EG_PANEL_PORT% panel
rem ONE safe pattern only: start "title" cmd /k call "full\path.bat"
rem   -> no nested quotes, no cd, no IF(...) blocks, no && in a block.
rem All single-instance checks live inside each sub-bat.
rem The panel sub-bat opens the browser by itself.

rem ---- P0: bypass the system proxy for every local hop ----
rem urllib in the gateways (submit / poll / download) inherits HTTP_PROXY.
rem The proxy port is dynamic, so use a host list: port-independent, always safe.
rem Every child window inherits these two variables.
set "NO_PROXY=127.0.0.1,localhost,::1"
set "no_proxy=127.0.0.1,localhost,::1"

echo.
echo ================================================================
echo   Starting ALL local gateways (+ local ComfyUI image/video groups)
echo ================================================================
echo.

echo [i] Starting ComfyUI        (8188) ...
start "ComfyUI-8188" cmd /k call "%ROOT%scripts\start-comfyui.bat"
ping -n 4 127.0.0.1 >nul

echo [i] Starting image adapter  (8198) ...
start "ComfyUI-Image-Adapter-8198" cmd /k call "%ROOT%image\comfyui_bridge\start-image-adapter.bat"
ping -n 3 127.0.0.1 >nul

echo [i] Starting video adapter  (8199) ...
start "ComfyUI-Video-Adapter-8199" cmd /k call "%ROOT%video\comfyui_bridge\start-adapter-safe.bat"
ping -n 3 127.0.0.1 >nul

echo [i] Starting video gateway  (%EG_VIDEO_PORT%, NO_PROXY) ...
rem NO_PROXY is inherited by this child window, so calling start-video.bat
rem directly is equivalent to the bridge's own launcher bat.
rem IMPORTANT: keep this whole file 100% ASCII. cmd parses .bat as GBK, so a
rem UTF-8 Chinese path here gets mangled and `call` fails silently.
start "Video-Gateway-%EG_VIDEO_PORT%" cmd /k call "%ROOT%video\start-video.bat"
ping -n 3 127.0.0.1 >nul

echo [i] Starting LFM3-Omni-2B  (%LFM3_PORT%) ...
rem Local model first: the LLM gateway group local-lfm3 needs this upstream.
rem No keepalive loop in start-lfm3-omni.bat, so stopping it is just a port kill.
start "LFM3-Omni-2B-%LFM3_PORT%" cmd /k call "%ROOT%scripts\start-lfm3-omni.bat"
call :wait_port %LFM3_PORT% 14

echo [i] Starting LLM gateway    (%EG_LLM_PORT%) ...
start "LLM-Gateway-%EG_LLM_PORT%" cmd /k call "%ROOT%llm\start-llm.bat"
ping -n 3 127.0.0.1 >nul

echo [i] Starting image gateway  (%EG_IMAGE_PORT%) ...
start "Image-Gateway-%EG_IMAGE_PORT%" cmd /k call "%ROOT%image\start-image.bat"
ping -n 3 127.0.0.1 >nul

echo [i] Starting TTS gateway   (%EG_TTS_PORT%) ...
start "TTS-Gateway-%EG_TTS_PORT%" cmd /k call "%ROOT%tts\start-tts.bat"
ping -n 3 127.0.0.1 >nul

rem Optional local Kokoro TTS (offline fallback): start only when installed.
if not exist "%ROOT%..\kokoro-local\venv\Scripts\python.exe" goto :skip_kokoro
if not exist "%ROOT%..\kokoro-local\models\kokoro-v1.1-zh.int8.onnx" goto :skip_kokoro
echo [i] Starting local Kokoro  (%KOKORO_PORT%) ...
start "Kokoro-TTS-%KOKORO_PORT%" cmd /k call "%ROOT%tts\start-kokoro.bat"
ping -n 3 127.0.0.1 >nul
:skip_kokoro

echo [i] Starting control panel  (%EG_PANEL_PORT%) ...
start "Gateway-Control-Panel-%EG_PANEL_PORT%" cmd /k call "%ROOT%control-panel\start-control-panel.bat"

echo.
echo ================================================================
echo [OK] All gateway windows launched (incl. local Kokoro if installed).
echo      Monitor       : http://127.0.0.1:%EG_PANEL_PORT%
echo      ComfyUI       : http://127.0.0.1:8188
echo      Image adapter : http://127.0.0.1:8198/healthz
echo      Video adapter : http://127.0.0.1:8199/healthz
echo ================================================================
echo.
echo Press any key to close this launcher (services keep running).
pause >nul
goto :eof

rem ---- wait until a port is LISTENING (max %2 rounds of ~2.5s) ----
rem Only the local model needs it: llama-server takes ~15s to load weights.
:wait_port
set "WPDONE="
for /l %%i in (1,1,%~2) do call :wait_once %~1
goto :eof

:wait_once
if defined WPDONE goto :eof
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":%~1" ^| findstr "LISTENING"') do set "WPDONE=1"
if not defined WPDONE ping -n 3 127.0.0.1 >nul
goto :eof
