@echo off
setlocal
cd /d "%~dp0"
set "GW=%~dp0"

rem ===== Enhanced: ports from config/enhanced-config.json =====
python "%~dp0../core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_IMAGE_PORT set "EG_IMAGE_PORT=8798"
title Image Gateway - port %EG_IMAGE_PORT% - text-to-image
echo ================================================================
echo   Image Gateway  (image-gateway)
echo   Port : %EG_IMAGE_PORT%
echo   Role : text-to-image / image-to-image (OpenAI-compatible)
echo   Auto-restart on crash : yes
echo   Stop : panel Stop button, or delete .stop-gateway
echo ================================================================

rem ===== Disable proxies for local-only gateway traffic =====
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "http_proxy="
set "https_proxy="
set "NO_PROXY=127.0.0.1,localhost"

rem ===== Image gateway (port %EG_IMAGE_PORT%) - auto restart on crash =====
rem POST http://127.0.0.1:%EG_IMAGE_PORT%/v1/images/generations
rem Shared keys: ..\shared\env.local.bat

set "PY=python"
where python >nul 2>&1 || set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"
if not exist "%PY%" set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"

set "SRC=%GW%image-gateway.py"
if not exist "%SRC%" (
  echo [!] Missing %SRC%
  pause
  exit /b 1
)

if exist "%GW%..\shared\env.local.bat" call "%GW%..\shared\env.local.bat"

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%EG_IMAGE_PORT%" ^| findstr "LISTENING"') do set "EXIST_PID=%%a"
if defined EXIST_PID (
  echo [i] Image gateway already running PID=%EXIST_PID%, this window is a watcher.
  goto :KEEPALIVE
)
rem fresh start: clear any stale .stop-gateway so a Start after a Stop is not aborted
if exist "%GW%.stop-gateway" (
  del "%GW%.stop-gateway" >nul 2>&1
  echo [i] cleared stale .stop-gateway before fresh start.
)

echo [image-gateway] starting on %EG_IMAGE_PORT% ...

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
