@echo off
setlocal
cd /d "%~dp0..\..\.."
rem ===== 借助 Harness 适配层, 打印 Cline 应填的 base_url / 协议信息 =====
rem Cline 是 VSCode 扩展, 不能由命令行直接拉起; 本脚本注入 env 后打印配置提示。
set "PY=python"
where python >nul 2>&1 || set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12.old.29728\python.exe"

echo ================================================================
echo   Harness 接入: Cline (VSCode 扩展)
echo   Cline 需在 VSCode 插件设置里手填, 这里给出正确取值:
echo   API Provider : OpenAI Compatible
echo   Base URL     : http://127.0.0.1:8797/v1  (端口以实际配置为准)
echo   API Key      : 任意值 (入站鉴权默认关闭)
echo   模型 ID       : 填网关 /v1/models 列出的模型名
echo ================================================================
echo.
echo [提示] 运行以下命令查看网关实际端口与模型清单:
echo   python core\port_cli.py all
echo   curl http://127.0.0.1:8797/v1/models
"%PY%" -m core.harnesses.launch cline --dry-run -- echo "see above"
endlocal
pause
