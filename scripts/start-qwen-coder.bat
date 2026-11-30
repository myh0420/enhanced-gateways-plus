@echo off
rem ============================================================
rem  Qwen2.5-Coder-7B-Instruct  local server  (default :5895)
rem  MUST stay pure ASCII (cmd parses .bat as GBK).
rem
rem  IMPORTANT (Pascal / GTX 1060):
rem    Flash Attention is NOT supported on this GPU, so KV cache
rem    quantization (-ctk/-ctv q8_0) does NOT work. Keep ctx small
rem    and KV in f16. 4k ctx is the safe point for 6GB.
rem ============================================================
setlocal
set "CUDA_BIN=E:\<USER>\AI\CUDA\v12.6\bin"
set "LLAMA_BIN=E:\<USER>\AI\llama.cpp\build-cuda\bin"
set "MODEL=E:\<USER>\AI\Models\Qwen2.5-Coder-7B\Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf"

if not defined CODER_PORT set "CODER_PORT=5895"
if not defined CODER_CTX  set "CODER_CTX=4096"

if not exist "%MODEL%" (
  echo [x] model not found: %MODEL%
  pause
  exit /b 1
)
if not exist "%LLAMA_BIN%\llama-server.exe" (
  echo [x] llama-server.exe not found in %LLAMA_BIN%
  pause
  exit /b 1
)

set "PATH=%CUDA_BIN%;%LLAMA_BIN%;%PATH%"

set "EXIST_PID="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /R /C:":%CODER_PORT% .*LISTENING"') do set "EXIST_PID=%%p"
if defined EXIST_PID (
  echo [i] port %CODER_PORT% already in use by PID=%EXIST_PID%, skip start.
  echo     API: http://127.0.0.1:%CODER_PORT%/v1
  exit /b 0
)

echo [i] loading Qwen2.5-Coder-7B-Instruct  port=%CODER_PORT%  ctx=%CODER_CTX%
echo     API: http://127.0.0.1:%CODER_PORT%/v1   model=qwen2.5-coder-7b
"%LLAMA_BIN%\llama-server.exe" ^
  -m "%MODEL%" ^
  --host 127.0.0.1 --port %CODER_PORT% ^
  -c %CODER_CTX% -ngl 99 -b 512 -ub 512 ^
  --jinja --alias qwen2.5-coder-7b

endlocal
