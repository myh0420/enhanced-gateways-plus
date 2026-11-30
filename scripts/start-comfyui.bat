@echo off
title ComfyUI-8188
setlocal

echo ================================================================
echo   ComfyUI  (port 8188, lowvram mode)
echo ================================================================

set "RUNNING="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8188" ^| findstr "LISTENING"') do set "RUNNING=1"
if defined RUNNING goto :already

rem Resolve ComfyUI root: try multiple derived paths so it works regardless of caller cwd.
set "COMFY_HOME=%~dp0..\..\..\comfyui"
if not exist "%COMFY_HOME%\venv\Scripts\activate.bat" (
    set "COMFY_HOME=%~dp0..\..\..\..\comfyui"
)
if not exist "%COMFY_HOME%\venv\Scripts\activate.bat" goto :novenv

cd /d "%COMFY_HOME%"

echo [i] Activating venv and starting ComfyUI ...
echo [i] GUI will be at http://127.0.0.1:8188
echo.
call venv\Scripts\activate.bat
python main.py --enable-cors-header --lowvram --cache-classic --reserve-vram 1
echo.
echo [!] ComfyUI exited with code %errorlevel%.
pause
exit /b 0

:already
echo [i] ComfyUI already listening on 8188 - nothing to start.
echo [i] This window can be closed safely.
pause
exit /b 0

:novenv
echo [ERROR] ComfyUI venv not found at %COMFY_HOME%\venv\Scripts\activate.bat
pause
exit /b 1
