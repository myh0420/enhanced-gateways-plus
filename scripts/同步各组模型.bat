@echo off
title Sync All Gateway Group Models
setlocal
set "ROOT=%~dp0..\"

rem ============================================================
rem  Sync available models for every gateway group.
rem   Step 1: auto_discover - re-probe whitelisted free providers
rem           for llm/image/video/tts (updates/creates groups).
rem   Step 2: LLM /admin/sync - pull latest /models from upstream,
rem           auto add/remove model members (hot-applies).
rem  NOTE: keep this file 100% ASCII (cmd parses .bat as GBK).
rem ============================================================

rem ---- locate python (PATH -> workbuddy bundle -> py launcher -> common paths) ----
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
  echo [ERROR] python not found. Install Python 3 or keep WorkBuddy installed.
  pause >nul
  exit /b 1
)
echo [INFO] using python: %PY%

rem ---- ports single source of truth (with fallback) ----
"%PY%" "%ROOT%core\port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_LLM_PORT set "EG_LLM_PORT=8797"
if not defined EG_IMAGE_PORT set "EG_IMAGE_PORT=8798"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"
if not defined EG_TTS_PORT set "EG_TTS_PORT=8796"

rem ---- bypass system proxy for all local hops ----
set "NO_PROXY=127.0.0.1,localhost,::1"
set "no_proxy=127.0.0.1,localhost,::1"

echo.
echo ================================================================
echo   Sync available models for all gateway groups
echo   Step 1: auto_discover on llm / image / video / tts
echo   Step 1.5: hot-reload config on listening gateways
echo   Step 2: LLM /admin/sync on port %EG_LLM_PORT%
echo ================================================================
echo.

rem ---- Step 1: auto_discover for every gateway ----
if not exist "%ROOT%shared\auto_discover.py" goto :skip_discover
echo ---- [Step 1] auto_discover (re-probe free providers) ----
call :discover llm
call :discover image
call :discover video
call :discover tts
goto :after_discover
:skip_discover
echo [WARN] shared\auto_discover.py not found - skip step 1.
:after_discover

rem ---- Step 1.5: hot-reload config so auto_discover changes take effect NOW ----
rem  NOTE: only llm/image/video expose /admin/settings reload_config; tts needs restart.
rem  Reload clears in-memory cooldown/streak counters - acceptable during an explicit sync.
echo.
echo ---- [Step 1.5] hot-reload config on listening gateways ----
call :reload llm  %EG_LLM_PORT%
call :reload image %EG_IMAGE_PORT%
call :reload video %EG_VIDEO_PORT%

echo.
rem ---- Step 2: LLM /admin/sync (only if gateway is listening) ----
echo ---- [Step 2] LLM /admin/sync (pull latest model list) ----
set "SYNC_STATE=OK"
set "LISTEN="
for /f "tokens=*" %%a in ('netstat -ano 2^>nul ^| findstr ":%EG_LLM_PORT%" ^| findstr "LISTENING"') do set "LISTEN=1"
if not defined LISTEN (
  echo [SKIP] LLM gateway not listening on %EG_LLM_PORT%. Start gateways first, then re-run.
  set "SYNC_STATE=SKIP"
  goto :done
)
echo [i] calling http://127.0.0.1:%EG_LLM_PORT%/admin/sync ...
echo [i] this pulls model lists from many upstreams and may take 1-5 minutes. Please wait...
set "SYNC_OUT=%TEMP%\eg_sync_result.json"
curl -s --noproxy "*" --max-time 600 "http://127.0.0.1:%EG_LLM_PORT%/admin/sync" -o "%SYNC_OUT%"
if errorlevel 1 (
  echo [ERROR] /admin/sync request failed ^(timeout or connection lost^).
  echo         The sync may still be running on the gateway; check llm\gateway.log.
  set "SYNC_STATE=FAIL"
  goto :done
)
if not exist "%SYNC_OUT%" (
  echo [ERROR] no response from /admin/sync.
  set "SYNC_STATE=FAIL"
  goto :done
)
"%PY%" -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print('changed=',d.get('changed'),' secs=',d.get('secs'),' groups=',len(d.get('results',[]))); [print('  -',r.get('group'),' ok=',r.get('ok'),' added=',len(r.get('added') or []),' removed=',len(r.get('removed') or []),(' skip='+r['skipped']) if r.get('skipped') else '') for r in d.get('results',[])]" "%SYNC_OUT%"
if errorlevel 1 set "SYNC_STATE=FAIL"
del "%SYNC_OUT%" >nul 2>&1

:done
echo.
echo ================================================================
if "%SYNC_STATE%"=="FAIL" (
  echo [FAILED] Step 2 had errors - see messages above.
  echo  * auto_discover config was hot-reloaded on llm/image/video ^(if listening^).
  echo  * TTS config changes still need a gateway restart.
) else if "%SYNC_STATE%"=="SKIP" (
  echo [DONE] Step 1 finished; Step 2 skipped ^(gateway not listening^).
  echo  * auto_discover config was hot-reloaded on llm/image/video ^(if listening^).
  echo  * TTS config changes still need a gateway restart.
) else (
  echo [OK] Sync finished.
  echo  * auto_discover config was hot-reloaded on llm/image/video ^(if listening^).
  echo  * LLM model members are hot-applied immediately.
  echo  * TTS config changes still need a gateway restart.
)
echo ================================================================
echo Press any key to close...
pause >nul
goto :eof

rem ---- subroutine: run auto_discover for one gateway dir ----
:discover
if not exist "%ROOT%shared\auto_discover.py" goto :eof
echo [i] auto_discover: %~1 ...
"%PY%" "%ROOT%shared\auto_discover.py" --gateway "%ROOT%%~1"
if errorlevel 1 echo [WARN] auto_discover %~1 returned error.
goto :eof

rem ---- subroutine: POST /admin/settings reload_config to a listening gateway ----
rem  args: %1=component name (also used as label), %2=port
rem  Silent success; any failure is a WARN only - never aborts the sync chain.
:reload
set "RL_PORT=%~2"
set "RL_LISTEN="
for /f "tokens=*" %%a in ('netstat -ano 2^>nul ^| findstr ":%RL_PORT%" ^| findstr "LISTENING"') do set "RL_LISTEN=1"
if not defined RL_LISTEN (
  echo [SKIP] reload %~1: not listening on %RL_PORT%.
  goto :eof
)
curl -s --noproxy "*" --max-time 20 -X POST "http://127.0.0.1:%RL_PORT%/admin/settings" -H "Content-Type: application/json" -d "{\"reload_config\":true}" -o "%TEMP%\eg_reload_%RL_PORT%.json"
if errorlevel 1 (
  echo [WARN] reload %~1 failed ^(curl error^). Restart gateway if config looks stale.
  goto :eof
)
"%PY%" -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print('[i] reload %s: ok=%s reloaded=%s' % (sys.argv[2], d.get('ok'), d.get('reloaded')))" "%TEMP%\eg_reload_%RL_PORT%.json" "%~1" 2>nul
if errorlevel 1 echo [WARN] reload %~1: unreadable response. Restart gateway if config looks stale.
del "%TEMP%\eg_reload_%RL_PORT%.json" >nul 2>&1
goto :eof
