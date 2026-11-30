@echo off
title ComfyUI Image Adapter - 8198 (single instance)
setlocal

rem 100% ASCII on purpose: cmd parses .bat as GBK, Chinese here breaks a
rem nested `cmd /k call` chain (see 8199 adapter lesson).
rem Exposes A1111-shaped /sdapi/v1/txt2img, drives a real ComfyUI /prompt workflow.

set "BUSY="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8198" ^| findstr "LISTENING"') do set "BUSY=1"
if defined BUSY goto :already

set "PY=%~dp0..\..\..\..\comfyui\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo [i] Starting ComfyUI image adapter on 8198 ...
echo [i] Python: %PY%
cd /d "%~dp0"
"%PY%" comfyui_image_adapter.py
echo [!] Adapter exited with code %errorlevel%.
exit /b 0

:already
echo [i] Adapter already listening on 8198 - nothing to start.
echo [i] This window can be closed safely.
exit /b 0
