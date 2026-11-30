@echo off
chcp 65001 >nul
title Video Gateway - local ComfyUI group enabled
setlocal

rem ===== Enhanced: 端口从 config/enhanced-config.json 解析 =====
python "%~dp0../../core/port_cli.py" all --env > "%TEMP%\eg_ports.bat" 2>nul
if exist "%TEMP%\eg_ports.bat" call "%TEMP%\eg_ports.bat"
if not defined EG_VIDEO_PORT set "EG_VIDEO_PORT=8799"

rem ===================================================================
rem  关键：视频网关用 urllib.request.urlopen，会继承系统 HTTP_PROXY。
rem  本机实测 HTTP_PROXY=http://127.0.0.1:64039 且没有 no_proxy，
rem  不带这两行时，网关访问 127.0.0.1:8199 / 下载 mp4 都会被代理抢走，
rem  报 "upstream connect failed / 目标计算机积极拒绝"。
rem  启动所有网关.bat 已在顶部统一设置 NO_PROXY / no_proxy，
rem  并且改为调用本脚本来启动视频网关，所以现在可以直接双击总启动脚本。
rem  本脚本仍保留独立设置，方便单独重启视频网关时使用。
rem ===================================================================
set "NO_PROXY=127.0.0.1,localhost,::1"
set "no_proxy=127.0.0.1,localhost,::1"

echo ================================================================
echo   视频网关 %EG_VIDEO_PORT%（含本地 ComfyUI 组 / NO_PROXY 已设置）
echo ================================================================
echo   NO_PROXY = %NO_PROXY%
echo.

call "%~dp0..\start-video.bat"
