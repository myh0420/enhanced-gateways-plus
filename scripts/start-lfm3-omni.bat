@echo off
setlocal
rem ============================================================
rem  LFM3-Omni-2B local server (llama.cpp CUDA build)
rem  OpenAI-compatible endpoint : http://127.0.0.1:5894/v1
rem  Model alias                : lfm3-omni-2b
rem  Weights                    : E:\<USER>\AI\Models\LFM3-Omni-2B
rem ============================================================

set "CUDA=E:\<USER>\AI\CUDA\v12.6"
set "LLAMA=E:\<USER>\AI\llama.cpp\build-cuda\bin"
set "MODELS=E:\<USER>\AI\Models\LFM3-Omni-2B"
set "MODEL=%MODELS%\LFM3-Omni-2B-Q4_K_M.gguf"
set "MMPROJ=%MODELS%\mmproj-LFM3-Omni-2B-Q4_K_M.gguf"
rem Port: honour LFM3_PORT from the parent launcher, else default 5894
if not defined LFM3_PORT set "LFM3_PORT=5894"
set "PORT=%LFM3_PORT%"
set "CTX=32768"

rem CUDA runtime DLLs MUST be on PATH, otherwise llama-server exits 0xC0000135
set "PATH=%LLAMA%;%CUDA%;%CUDA%\bin;%PATH%"

if not exist "%MODEL%" (
  echo [ERROR] model file not found:
  echo         %MODEL%
  pause
  exit /b 1
)

rem already listening? do not start a second instance
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%PORT%" ^| findstr "LISTENING"') do set "EXIST_PID=%%a"
if defined EXIST_PID (
  echo [i] port %PORT% already in use by PID=%EXIST_PID%, skip start.
  echo     API: http://127.0.0.1:%PORT%/v1
  rem auto-close: this window was spawned by the launcher, keep it from piling up
  ping -n 4 127.0.0.1 >nul
  exit /b 0
)

title LFM3-Omni-2B  llama-server  :%PORT%
echo ============================================================
echo   LFM3-Omni-2B  (Q4_K_M, CUDA, 99 layers offloaded)
echo   API   : http://127.0.0.1:%PORT%/v1
echo   Model : lfm3-omni-2b
echo   Note  : text + image chat. Speech synthesis uses llama-tts.
echo ============================================================

if exist "%MMPROJ%" (
  "%LLAMA%\llama-server.exe" -m "%MODEL%" --mmproj "%MMPROJ%" ^
    --host 127.0.0.1 --port %PORT% -c %CTX% -ngl 99 --jinja --alias lfm3-omni-2b
) else (
  echo [i] mmproj not found, starting text-only.
  "%LLAMA%\llama-server.exe" -m "%MODEL%" ^
    --host 127.0.0.1 --port %PORT% -c %CTX% -ngl 99 --jinja --alias lfm3-omni-2b
)

echo.
echo [i] server exited with code %errorlevel%
pause
