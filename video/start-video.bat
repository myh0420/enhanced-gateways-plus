@echo off
setlocal
cd /d "%~dp0"
set "GW=%~dp0"

rem ===== Enhanced: ports from config/enhanced-config.json =====
python "%~dp0../core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"

rem ===== clear proxy so outbound goes direct (gw_core also forces NO_PROXY=* on import) =====
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "http_proxy="
set "https_proxy="
set "NO_PROXY=127.0.0.1,localhost"

title Video Gateway - port %EG_VIDEO_PORT% - video generation
echo ================================================================
echo   Video Gateway  (video-gateway)
echo   Port : %EG_VIDEO_PORT%
echo   Role : AI video generation (async tasks)
echo   Auto-restart on crash : yes
echo   Stop : panel Stop button, or delete .stop-gateway
echo ================================================================

rem ===== Video gateway (port %EG_VIDEO_PORT%) - auto restart on crash =====
rem POST http://127.0.0.1:%EG_VIDEO_PORT%/v1/videos        (async task)
rem GET  http://127.0.0.1:%EG_VIDEO_PORT%/v1/videos/<id>?wait=<sec>
rem Shared keys: ..\shared\env.local.bat

set "PY=python"
where python >nul 2>&1 || set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"
if not exist "%PY%" set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"

set "SRC=%GW%video-gateway.py"
if not exist "%SRC%" (
  echo [!] Missing %SRC%
  pause
  exit /b 1
)

if exist "%GW%..\shared\env.local.bat" call "%GW%..\shared\env.local.bat"

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%EG_VIDEO_PORT%" ^| findstr "LISTENING"') do set "EXIST_PID=%%a"
if defined EXIST_PID (
  echo [i] Video gateway already running PID=%EXIST_PID%, this window is a watcher.
  goto :KEEPALIVE
)
rem fresh start: clear any stale .stop-gateway so a Start after a Stop is not aborted
if exist "%GW%.stop-gateway" (
  del "%GW%.stop-gateway" >nul 2>&1
  echo [i] cleared stale .stop-gateway before fresh start.
)

echo [video-gateway] starting on %EG_VIDEO_PORT% ...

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
