@echo off
rem ============================================================
rem  Enhanced Gateways - 环境变量 KEY 模板
rem  用途: 复制本文件为 env.local.bat, 然后填入你自己的 key。
rem  本模板不含任何真实密钥; env.local.bat 已被 .gitignore 排除。
rem
rem  用法:
rem    copy env.template.bat env.local.bat
rem    编辑 env.local.bat, 把下面的 YOUR_XXX_KEY 换成真实值
rem    用不到的变量可留空或删行
rem ============================================================

rem --- 主链路 API Key (少数凭证走 env: 引用, 也可作为凭证库的兜底来源) ---
set AGNES_API_KEY=YOUR_AGNES_KEY
set DASHSCOPE_API_KEY=YOUR_DASHSCOPE_KEY
set FREETHEAI_API_KEY=YOUR_FREETHEAI_KEY
set MODELSCOPE_API_KEY=YOUR_MODELSCOPE_KEY
set NOVAI_API_KEY=YOUR_NOVAI_KEY
set NVIDIA_API_KEY=YOUR_NVIDIA_KEY
set REQUESTY_API_KEY=YOUR_REQUESTY_KEY
set UNOROUTER_API_KEY=YOUR_UNOROUTER_KEY
set ZHIPU_API_KEY=YOUR_ZHIPU_KEY

rem --- TTS: Boson key 已归入集中凭证库 ref:boson#0, 这里不再放明文 ---
rem --- edge-tts (免费) 与 kokoro (本地) 免密钥, 无需配置 ---
