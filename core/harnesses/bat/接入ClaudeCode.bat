@echo off
setlocal
cd /d "%~dp0..\..\.."
rem ===== 借助 Harness 适配层, 让 Claude Code 走本地 LLM 网关 =====
rem 端口从 config/enhanced-config.json 读取; Gateway 需先启动(启动所有网关.bat)
set "PY=python"
where python >nul 2>&1 || set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"

echo ================================================================
echo   Harness 接入: Claude Code -^> 本地网关
echo   退出后自动还原环境变量, 不影响其它窗口
echo ================================================================
"%PY%" -m core.harnesses.launch claude-code -- claude %*
endlocal
