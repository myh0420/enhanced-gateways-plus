@echo off
setlocal
cd /d "%~dp0"
set "GW=%~dp0"

rem ===== Enhanced: ports from config/enhanced-config.json =====
python "%~dp0../core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_LLM_PORT set "EG_LLM_PORT=8797"

rem ===== clear proxy so outbound goes direct (gw_core also forces NO_PROXY=* on import) =====
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "http_proxy="
set "https_proxy="
set "NO_PROXY=127.0.0.1,localhost"

title LLM Gateway - port %EG_LLM_PORT% - chat/inference/stream
echo ================================================================
echo   LLM Gateway  (free-llm-gateway)
echo   Port : %EG_LLM_PORT%
echo   Role : text chat / reasoning / streaming (OpenAI-compatible)
echo   Auto-restart on crash : yes
echo   Stop : panel Stop button, or delete .stop-gateway
echo ================================================================

rem ===== LLM gateway (port %EG_LLM_PORT%) - auto restart on crash =====
rem Shared keys live in ..\shared\env.local.bat (all three gateways read the same file)

set "PY=python"
where python >nul 2>&1 || set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"
if not exist "%PY%" set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"

set "SRC=%GW%free_llm_gateway.py"
if not exist "%SRC%" (
  echo [!] Missing %SRC%
  pause
  exit /b 1
)

if exist "%GW%..\shared\env.local.bat" call "%GW%..\shared\env.local.bat"

rem Already listening? then this window is only a keepalive watcher (no duplicate start)
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%EG_LLM_PORT%" ^| findstr "LISTENING"') do set "EXIST_PID=%%a"
if defined EXIST_PID (
  echo [i] LLM gateway already running PID=%EXIST_PID%, this window is a watcher.
  goto :KEEPALIVE
)
rem fresh start: clear any stale .stop-gateway so a Start after a Stop is not aborted
if exist "%GW%.stop-gateway" (
  del "%GW%.stop-gateway" >nul 2>&1
  echo [i] cleared stale .stop-gateway before fresh start.
)

echo [llm-gateway] starting on %EG_LLM_PORT% ...

rem ===== auto-discover free (keyless) providers before launch =====
if exist "%GW%..\shared\auto_discover.py" (
  echo [auto-discover] probing free keyless providers ...
  "%PY%" "%GW%..\shared\auto_discover.py" --gateway "%GW%." >> "%GW%auto_discover.log" 2>&1
)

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
