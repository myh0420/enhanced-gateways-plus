@echo off
setlocal
cd /d "%~dp0"
rem ================================================================
rem  Local Kokoro TTS server (kokoro-onnx, OpenAI-compatible)
rem  Serves http://127.0.0.1:8880/v1/audio/speech
rem  Consumed by tts-config.json source "kokoro" (type: openai).
rem  Runtime lives in ..\..\kokoro-local relative to this script (venv + models + logs).
rem  Kokoro-82M v1.1-zh: Apache-2.0, free + commercial use, no key.
rem  NOTE: "kokoro-fastapi" is NOT on PyPI. This build uses kokoro-onnx
rem        (Python 3.13 compatible, CPU-only, no torch, no Docker).
rem ================================================================

rem ===== clear proxy (local service only) =====
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "http_proxy="
set "https_proxy="
set "ALL_PROXY="
set "NO_PROXY=127.0.0.1,localhost"

rem ===== keep every cache on E: drive =====
set "TMP=%~dp0..\..\_cache\tmp"
set "TEMP=%~dp0..\..\_cache\tmp"
set "HF_HOME=%~dp0..\..\_cache\huggingface"
set "HF_ENDPOINT=https://hf-mirror.com"

if not defined KOKORO_LOCAL_ROOT set "KOKORO_LOCAL_ROOT=%~dp0..\..\kokoro-local"
if not defined KOKORO_PORT set "KOKORO_PORT=8880"
set "PY=%KOKORO_LOCAL_ROOT%\venv\Scripts\python.exe"
set "SRV=%KOKORO_LOCAL_ROOT%\kokoro_server.py"
set "MODEL=%KOKORO_LOCAL_ROOT%\models\kokoro-v1.1-zh.int8.onnx"
set "VOICES=%KOKORO_LOCAL_ROOT%\models\voices-v1.1-zh.bin"
set "SENTINEL=%KOKORO_LOCAL_ROOT%\.stop-gateway"

title Local Kokoro TTS - port %KOKORO_PORT%

echo ================================================================
echo   Local Kokoro TTS  (kokoro-onnx / OpenAI-compatible)
echo   Port : %KOKORO_PORT%
echo   Root : %KOKORO_LOCAL_ROOT%
echo   Role : offline fallback for TTS gateway, no cloud / no key
echo ================================================================

if not exist "%PY%" (
  echo [!] venv missing: %PY%
  echo [!] Install: python -m venv "%KOKORO_LOCAL_ROOT%\venv"
  echo [!] then:    pip install kokoro-onnx fastapi uvicorn soundfile
  pause
  exit /b 1
)
if not exist "%SRV%" (
  echo [!] server script missing: %SRV%
  pause
  exit /b 1
)
if not exist "%MODEL%" (
  echo [!] model missing: %MODEL%
  pause
  exit /b 1
)
if not exist "%VOICES%" (
  echo [!] voices pack missing: %VOICES%
  pause
  exit /b 1
)
if exist "%SENTINEL%" del "%SENTINEL%"

:LOOP
echo [i] starting Kokoro server (first load ~3s) ...
"%PY%" "%SRV%"
if exist "%SENTINEL%" (
  echo [i] stop sentinel found, exiting.
  exit /b 0
)
echo [!] Kokoro server exited (code %errorlevel%), restarting in 5s ...
ping -n 6 127.0.0.1 >nul
goto :LOOP
