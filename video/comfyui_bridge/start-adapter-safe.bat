@echo off
title ComfyUI Video Adapter - 8199 (single instance)
setlocal

rem Self-contained launcher: 100% ASCII, no call into the Chinese-echo bat.
rem cmd parses .bat as GBK; start-adapter.bat uses chcp 65001 + Chinese echo
rem lines, which break when invoked from a nested cmd /k call chain.
rem Same python selection as the original bat (ComfyUI venv has cv2 / PIL).
rem The outer launcher uses cmd /k, so this window stays open on crash.

set "BUSY="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8199" ^| findstr "LISTENING"') do set "BUSY=1"
if defined BUSY goto :already

set "PY=%~dp0..\..\..\..\comfyui\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo [i] Starting ComfyUI video adapter on 8199 ...
echo [i] Python: %PY%
cd /d "%~dp0"
"%PY%" comfyui_video_adapter.py
echo [!] Adapter exited with code %errorlevel%.
exit /b 0

:already
echo [i] Adapter already listening on 8199 - nothing to start.
echo [i] This window can be closed safely.
exit /b 0
