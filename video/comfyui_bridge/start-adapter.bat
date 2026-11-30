@echo off
chcp 65001 >nul
title ComfyUI Video Adapter - port 8199
cd /d "%~dp0"

echo ================================================================
echo   ComfyUI -^> Video Gateway 适配服务   (port 8199)
echo ================================================================
echo.
echo   前提: ComfyUI 8188 必须已启动（可用 ..\..\start-comfyui.bat）
echo   本服务把 /prompt + /history 伪装成视频网关的异步视频协议。
echo   必须留在后台运行，关掉窗口 = 本地视频组不可用。
echo.

set "PY=%~dp0..\..\..\..\comfyui\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

"%PY%" "%~dp0comfyui_video_adapter.py"
echo.
echo [!] 适配服务已退出，code=%errorlevel%
pause
