@echo off
setlocal
cd /d "%~dp0"
set "GW=%~dp0"

rem ===== Enhanced: ports from config/enhanced-config.json =====
python "%~dp0../core/port_cli.py" tts --env > "%TEMP%\eg_tts_port.bat" 2>nul
if exist "%TEMP%\eg_tts_port.bat" call "%TEMP%\eg_tts_port.bat"
if not defined EG_TTS_PORT set "EG_TTS_PORT=8796"

rem ===== clear proxy so outbound goes direct (gw_core also forces NO_PROXY=* on import) =====
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "http_proxy="
set "https_proxy="
set "NO_PROXY=127.0.0.1,localhost"

title TTS Gateway - port %EG_TTS_PORT% - text to speech
echo ================================================================
echo   TTS Gateway  (tts-gateway)
echo   Port : %EG_TTS_PORT%
echo   Role : text to speech (OpenAI-compatible /v1/audio/speech)
echo   Auto-restart on crash : yes
echo   Stop : panel Stop button, or delete .stop-gateway
echo ================================================================

rem ===== pick python (same as other gateways) =====
set "PY=python"
where python >nul 2>&1 || set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"
if not exist "%PY%" set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"

set "SRC=%GW%tts-gateway.py"
if not exist "%SRC%" (
  echo [!] Missing %SRC%
  pause
  exit /b 1
)

if exist "%GW%..\shared\env.local.bat" call "%GW%..\shared\env.local.bat"

rem Already listening? then this window is only a keepalive watcher (no duplicate start)
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%EG_TTS_PORT%" ^| findstr "LISTENING"') do set "EXIST_PID=%%a"
if defined EXIST_PID (
  echo [i] TTS gateway already running PID=%EXIST_PID%, this window is a watcher.
  goto :KEEPALIVE
)
rem fresh start: clear any stale .stop-gateway so a Start after a Stop is not aborted
if exist "%GW%.stop-gateway" (
  del "%GW%.stop-gateway" >nul 2>&1
  echo [i] cleared stale .stop-gateway before fresh start.
)

echo [tts-gateway] starting on %EG_TTS_PORT% ...

:LOOP
if exist "%GW%.stop-gateway" (
  del "%GW%.stop-gateway" >nul 2>&1
  echo [i] stop requested via control-panel, exiting loop.
  goto :EOF
)
echo [i] launching ...
"%PY%" "%SRC%"
echo [!] exited (code %errorlevel%).
if exist "%GW%.stop-gateway" (
  del "%GW%.stop-gateway" >nul 2>&1
  echo [i] stop requested, not restarting.
  goto :EOF
)
echo [i] restarting in 3s ...
ping -n 4 127.0.0.1 >nul
goto :LOOP

:KEEPALIVE
echo [i] Ctrl+C to close this window (gateway keeps running).
:WAIT
if exist "%GW%.stop-gateway" (
  del "%GW%.stop-gateway" >nul 2>&1
  echo [i] stop requested, exiting watcher.
  goto :EOF
)
ping -n 3601 127.0.0.1 >nul
goto :WAIT
