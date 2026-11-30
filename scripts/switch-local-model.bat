@echo off
setlocal
rem ============================================================
rem  Switch the ONE local llama-server this 6GB GPU can hold.
rem
rem    switch-local-model.bat lfm3    -> LFM3-Omni-2B   :5894 (ctx 32k)
rem    switch-local-model.bat coder   -> Qwen2.5-Coder-7B :5895 (ctx 4k)
rem    switch-local-model.bat stop    -> stop both
rem    switch-local-model.bat status  -> show what is listening
rem
rem  Why: LFM3 takes ~2.5GB VRAM, the 7B needs ~4.4GB. 6144MB total,
rem  so they can never run at the same time. Switch kills the other one.
rem
rem  MUST stay pure ASCII (cmd parses .bat as GBK).
rem ============================================================
set "ROOT=%~dp0.."
set "MODE=%~1"

if /i "%MODE%"=="status" goto :status
if /i "%MODE%"=="stop"   goto :stop
if /i "%MODE%"=="lfm3"   goto :lfm3
if /i "%MODE%"=="coder"  goto :coder

echo.
echo  usage: switch-local-model.bat  lfm3 ^| coder ^| stop ^| status
echo.
pause
exit /b 1

:lfm3
call :kill 5895
call :kill 5894
echo [i] starting LFM3-Omni-2B on 5894 ...
start "LFM3-Omni-2B-5894" cmd /k call "%ROOT%\scripts\start-lfm3-omni.bat"
goto :done

:coder
call :kill 5894
call :kill 5895
echo [i] starting Qwen2.5-Coder-7B on 5895 ...
start "Qwen2.5-Coder-7B-5895" cmd /k call "%ROOT%\scripts\start-qwen-coder.bat"
goto :done

:stop
call :kill 5894
call :kill 5895
echo [i] local model servers stopped.
goto :done

:status
set "L="
set "C="
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":5894 " ^| findstr "LISTENING"') do set "L=%%a"
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":5895 " ^| findstr "LISTENING"') do set "C=%%a"
if defined L echo  5894 LFM3-Omni-2B        PID=%L%
if not defined L echo  5894 LFM3-Omni-2B        (not running)
if defined C echo  5895 Qwen2.5-Coder-7B   PID=%C%
if not defined C echo  5895 Qwen2.5-Coder-7B   (not running)
goto :done

:kill
set "KP="
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":%~1 " ^| findstr "LISTENING"') do set "KP=%%a"
if not defined KP goto :eof
echo [i] stopping PID=%KP% on port %~1 ...
taskkill /PID %KP% /F >nul 2>&1
ping -n 3 127.0.0.1 >nul
goto :eof

:done
echo.
echo [OK] done. Both local models are served through the LLM gateway on 8797.
echo      In WorkBuddy pick the model named "... (local / gateway 8797)".
echo.
