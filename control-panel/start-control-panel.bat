@echo off
title Gateway-Control-Panel-Launcher
setlocal
cd /d "%~dp0"

rem ---- locate python (robust: PATH -> workbuddy bundle -> py launcher -> common paths) ----
set "PY="
where python >nul 2>&1 && set "PY=python"
if not defined PY (
  for /d %%d in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
    if not defined PY if exist "%%d\python.exe" set "PY=%%d\python.exe"
  )
)
if not defined PY (
  where py >nul 2>&1
  if not errorlevel 1 set "PY=py"
)
if not defined PY (
  for %%p in (
    "C:\Python313\python.exe"
    "C:\Python312\python.exe"
    "C:\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  ) do ( if not defined PY if exist %%p set "PY=%%p" )
)
if not defined PY (
  echo [ERROR] python not found.
  echo Install Python 3, or keep WorkBuddy installed - it bundles python.
  pause >nul
  exit /b 1
)
echo [INFO] using python: %PY%

python "%~dp0../core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_PANEL_PORT set "EG_PANEL_PORT=8897"

set "PORT=%EG_PANEL_PORT%"
set "URL=http://127.0.0.1:%PORT%"

rem check if port already in use (a previous instance may still be running)
set "INUSE="
for /f "tokens=*" %%a in ('netstat -ano 2^>nul ^| findstr ":%PORT%" ^| findstr "LISTENING"') do set "INUSE=1"
if defined INUSE (
  echo [INFO] Port %PORT% already in use. An instance is probably running.
  echo Opening the existing panel in your browser...
  goto :open
)

rem launch server in its own window. /k keeps the window open on crash.
rem Use a full path to server.py (which resolves paths from __file__),
rem so no cd is needed and no trailing-backslash quote escaping appears.
echo [INFO] Launching control panel with: %PY%
if "%PY%"=="py" (
  start "Gateway-Control-Panel-%PORT%" cmd /k "py -3 -u "%~dp0server.py""
) else (
  start "Gateway-Control-Panel-%PORT%" cmd /k ""%PY%" -u "%~dp0server.py""
)
if errorlevel 1 (
  echo [ERROR] Failed to start the server window.
  pause >nul
  exit /b 1
)

echo [INFO] Starting control-panel server, please wait...
ping -n 6 127.0.0.1 >nul

:open
set "EDGE=msedge.exe"
where %EDGE% >nul 2>&1
if not errorlevel 1 (
  start "" %EDGE% --app=%URL%
  goto :done
)
set "CHROME=chrome.exe"
where %CHROME% >nul 2>&1
if not errorlevel 1 (
  start "" %CHROME% --app=%URL%
  goto :done
)
start "" "%URL%"

:done
echo Control panel opened. The server runs in a separate window.
echo Close the Gateway-Control-Panel-%PORT% server window to stop the service.
echo Press any key to close this launcher window (the service keeps running).
pause >nul
