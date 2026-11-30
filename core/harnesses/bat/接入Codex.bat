@echo off
setlocal
cd /d "%~dp0..\..\.."
rem ===== 借助 Harness 适配层, 让 Codex CLI 走本地网关(Responses 协议) =====
set "PY=python"
where python >nul 2>&1 || set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"

echo ================================================================
echo   Harness 接入: Codex -^> 本地网关 (Responses 协议)
echo   退出后自动还原环境变量, 不影响其它窗口
echo ================================================================
"%PY%" -m core.harnesses.launch codex -- codex %*
endlocal
