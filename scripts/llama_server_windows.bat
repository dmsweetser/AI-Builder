@echo off
REM ===========================================================================
REM AI-Builder -- llama.cpp Server (Windows) -- Consolidated
REM Single entry point for all models. Menu-driven or command-line.
REM No model variables, no functions. Everything literal. TLS ignored (-k).
REM ===========================================================================

setlocal enabledelayedexpansion

cd /d "%~dp0" || ( echo [error] Could not cd. & exit /b 1 )

REM ===========================================================================
REM GPU detection
REM ===========================================================================
set "HAS_CUDA=0"
where wmic >nul 2>&1
if errorlevel 1 goto :check_gpu_ps
for /f "tokens=*" %%G in ('wmic path win32_VideoController where "adapterram>0" get name 2^>nul ^| findstr /i /c:"NVIDIA" /c:"RTX" /c:"GTX"') do set "HAS_CUDA=1"
goto :check_gpu_done
:check_gpu_ps
for /f "usebackq delims=" %%G in (`powershell -NoProfile -Command "if ((Get-CimInstance Win32_VideoController).Name -match 'NVIDIA') { echo Y }" 2^>nul`) do set "HAS_CUDA=1"
:check_gpu_done

where git >nul 2>&1 || ( echo [warn] git not found & exit /b 1 )
where curl >nul 2>&1 || ( echo [warn] curl not found & exit /b 1 )
where tar >nul 2>&1 || ( echo [warn] tar not found. Need 7-Zip or PowerShell. )

set "LLAMA_DIR=%~dp0llama.cpp-bin"
set "PORT=8080"
set "GPU="
if "%HAS_CUDA%"=="1" set "GPU=--n-gpu-layers 999"

REM ===========================================================================
REM Install llama.cpp if missing
REM ===========================================================================
if exist "%LLAMA_DIR%\llama-server.exe" goto :menu

if "%HAS_CUDA%"=="1" (
  if exist "C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13" (
    curl -fSL -k -o "%TEMP%\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/llama-b12387-bin-win-cuda-13.5-x64.zip"
    curl -fSL -k -o "%TEMP%\cudart.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/cudart-llama-bin-win-cuda-13.5-x64.zip"
  ) else (
    curl -fSL -k -o "%TEMP%\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/llama-b12387-bin-win-cuda-12.4-x64.zip"
    curl -fSL -k -o "%TEMP%\cudart.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/cudart-llama-bin-win-cuda-12.4-x64.zip"
  )
) else (
  curl -fSL -k -o "%TEMP%\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/llama-b12387-bin-win-cpu-x64.zip"
) || ( echo [error] Download failed. & exit /b 1 )

if not exist "%LLAMA_DIR%" mkdir "%LLAMA_DIR%"
tar -xf "%TEMP%\llama.zip" -C "%TEMP%" 2>nul
if errorlevel 1 (
  for %%P in ("%ProgramFiles%\PowerShell\7\pwsh.exe" "%ProgramFiles%\PowerShell\PowerShell\7\pwsh.exe" "%ProgramFiles%\PowerShell\6\pwsh.exe") do (
    if exist "%%~P" ( "%%~P" -NoProfile -Command "Expand-Archive -LiteralPath '%TEMP%\llama.zip' -DestinationPath '%TEMP%' -Force" && goto :llama_copied )
  )
  if exist "%ProgramFiles%\7-Zip\7z.exe" ( "%ProgramFiles%\7-Zip\7z.exe" x "%TEMP%\llama.zip" -o"%TEMP%" -y >nul 2>&1 && goto :llama_copied )
  echo [error] Extract failed. & exit /b 1
)
:llama_copied
for /d %%D in ("%TEMP%\llama-*") do ( if exist "%%D\llama-server.exe" xcopy "%%D\*" "%LLAMA_DIR%\" /E /I /Y >nul 2>&1 )
if not exist "%LLAMA_DIR%\llama-server.exe" if exist "%TEMP%\llama-server.exe" xcopy "%TEMP%\*" "%LLAMA_DIR%\" /E /I /Y >nul 2>&1

if "%HAS_CUDA%"=="1" if exist "%TEMP%\cudart.zip" (
  tar -xf "%TEMP%\cudart.zip" -C "%TEMP%" 2>nul
  for /d %%D in ("%TEMP%\cudart-*") do xcopy "%%D\*.dll" "%LLAMA_DIR%\" /Y >nul 2>&1
  if exist "%TEMP%\*.dll" xcopy "%TEMP%\*.dll" "%LLAMA_DIR%\" /Y >nul 2>&1
  echo [llama_server] CUDA runtime libraries installed.
)
del /q "%TEMP%\llama.zip" "%TEMP%\cudart.zip" >nul 2>&1
if not exist "%LLAMA_DIR%\llama-server.exe" ( echo [error] llama-server.exe not found. & exit /b 1 )
echo [llama_server] llama-server installed.

REM ===========================================================================
REM Menu
REM ===========================================================================
:menu
set "CHOICE=%~1"
if "%CHOICE%"=="" (
  echo.
  echo ==========================================================
  echo   AI-Builder -- llama.cpp Server (Windows)
  echo ==========================================================
  echo.
  echo   1) Ministral-3-14B       (256K ctx, Q4_K_M)
  echo   2) Devstral-Small-2-24B  (256K ctx, Q4_K_M)
  echo   3) Gemma-4-26B-A4B-it    (256K ctx, Q4_K_M, MTP)
  echo   4) Gemma-4-E4B-it        (128K ctx, Q4_K_M)
  echo   5) Gemma-4-E2B-it        (128K ctx, Q4_K_M)
  echo   6) Qwen3.6-35B-A3B       (256K ctx, IQ4_XS, MTP)
  echo   8) LFM2.5-24B-A2B        (128K ctx, Q4_K_M)
  echo   9) LFM2.5-1.2B-Instruct  (32K ctx, Q4_K_M)
  echo   7) Download ALL models
  echo   0) Exit
  echo.
  echo   (all models use port %PORT%)
  echo.
  echo   Or run: llama_server_windows.bat ^<ministral^|devstral^|gemma4^|gemma4_small^|gemma4_e2b^|qwen36^|lfm25_24b^|lfm25_1_2b^|all^>
  echo.
  set /p "CHOICE=Select model [1-7, 0=exit]: "
)

set "KEY="
if "%CHOICE%"=="1" set "KEY=ministral"
if "%CHOICE%"=="2" set "KEY=devstral"
if "%CHOICE%"=="3" set "KEY=gemma4"
if "%CHOICE%"=="4" set "KEY=gemma4_small"
if "%CHOICE%"=="5" set "KEY=gemma4_e2b"
if "%CHOICE%"=="6" set "KEY=qwen36"
if "%CHOICE%"=="8" set "KEY=lfm25_24b"
if "%CHOICE%"=="9" set "KEY=lfm25_1_2b"
if "%CHOICE%"=="7" set "KEY=all"
if "%CHOICE%"=="ministral" set "KEY=ministral"
if "%CHOICE%"=="devstral" set "KEY=devstral"
if "%CHOICE%"=="gemma4" set "KEY=gemma4"
if "%CHOICE%"=="gemma4_small" set "KEY=gemma4_small"
if "%CHOICE%"=="gemma4_e2b" set "KEY=gemma4_e2b"
if "%CHOICE%"=="qwen36" set "KEY=qwen36"
if "%CHOICE%"=="lfm25_24b" set "KEY=lfm25_24b"
if "%CHOICE%"=="lfm25_1_2b" set "KEY=lfm25_1_2b"
if "%CHOICE%"=="all" set "KEY=all"
if "%CHOICE%"=="0" ( echo [llama_server] Goodbye. & exit /b 0 )

if "%KEY%"=="" ( echo [error] Invalid choice. & goto :menu )

REM ===========================================================================
REM Download models
REM ===========================================================================
if "%KEY%"=="all" (
  call :download_ministral
  call :download_devstral
  call :download_gemma4
  call :download_gemma4_small
  call :download_gemma4_e2b
  call :download_qwen36
  call :download_lfm25_24b
  call :download_lfm25_1_2b
  echo [llama_server] All models downloaded. Use this script to start a server.
  exit /b 0
)

REM Download requested model
if "%KEY%"=="ministral" call :download_ministral
if "%KEY%"=="devstral" call :download_devstral
if "%KEY%"=="gemma4" call :download_gemma4
if "%KEY%"=="gemma4_small" call :download_gemma4_small
if "%KEY%"=="gemma4_e2b" call :download_gemma4_e2b
if "%KEY%"=="qwen36" call :download_qwen36
if "%KEY%"=="lfm25_24b" call :download_lfm25_24b
if "%KEY%"=="lfm25_1_2b" call :download_lfm25_1_2b

REM Set PATH and start
set "PATH=%LLAMA_DIR%;%PATH%"

if "%KEY%"=="ministral" goto :start_ministral
if "%KEY%"=="devstral" goto :start_devstral
if "%KEY%"=="gemma4" goto :start_gemma4
if "%KEY%"=="gemma4_small" goto :start_gemma4_small
if "%KEY%"=="gemma4_e2b" goto :start_gemma4_e2b
if "%KEY%"=="qwen36" goto :start_qwen36
if "%KEY%"=="lfm25_24b" goto :start_lfm25_24b
if "%KEY%"=="lfm25_1_2b" goto :start_lfm25_1_2b

echo [error] Unknown model: %KEY%
exit /b 1

REM ===========================================================================
REM Download helpers
REM ===========================================================================
:download_ministral
if not exist "%~dp0models\Ministral-3-14B-Instruct-2512-Q4_K_M" mkdir "%~dp0models\Ministral-3-14B-Instruct-2512-Q4_K_M"
if not exist "%~dp0models\Ministral-3-14B-Instruct-2512-Q4_K_M\Ministral-3-14B-Instruct-2512-Q4_K_M.gguf" (
  echo [llama_server] Downloading Ministral-3-14B model...
  curl -fSL -k -C - -o "%~dp0models\Ministral-3-14B-Instruct-2512-Q4_K_M\Ministral-3-14B-Instruct-2512-Q4_K_M.gguf" "https://huggingface.co/unsloth/Ministral-3-14B-Instruct-2512-GGUF/resolve/main/Ministral-3-14B-Instruct-2512-Q4_K_M.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] Ministral-3-14B model already present. )
if not exist "%~dp0models\Ministral-3-14B-Instruct-2512-Q4_K_M\mmproj-F16.gguf" (
  curl -fSL -k -C - -o "%~dp0models\Ministral-3-14B-Instruct-2512-Q4_K_M\mmproj-F16.gguf" "https://huggingface.co/unsloth/Ministral-3-14B-Instruct-2512-GGUF/resolve/main/mmproj-F16.gguf?download=true" || ( echo [warn] mmproj failed -- text-only. )
) else ( echo [llama_server] Ministral mmproj already present. )
goto :eof

:download_devstral
if not exist "%~dp0models\Devstral-Small-2-24B-Instruct-2512-Q4_K_M" mkdir "%~dp0models\Devstral-Small-2-24B-Instruct-2512-Q4_K_M"
if not exist "%~dp0models\Devstral-Small-2-24B-Instruct-2512-Q4_K_M\Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf" (
  echo [llama_server] Downloading Devstral-Small-2-24B model...
  curl -fSL -k -C - -o "%~dp0models\Devstral-Small-2-24B-Instruct-2512-Q4_K_M\Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf" "https://huggingface.co/unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF/resolve/main/Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] Devstral-Small-2-24B model already present. )
if not exist "%~dp0models\Devstral-Small-2-24B-Instruct-2512-Q4_K_M\mmproj-F32.gguf" (
  curl -fSL -k -C - -o "%~dp0models\Devstral-Small-2-24B-Instruct-2512-Q4_K_M\mmproj-F32.gguf" "https://huggingface.co/unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF/resolve/main/mmproj-F32.gguf?download=true" || ( echo [warn] mmproj failed -- text-only. )
) else ( echo [llama_server] Devstral mmproj already present. )
goto :eof

:download_gemma4
if not exist "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M" mkdir "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M"
if not exist "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M\gemma-4-26B-A4B-it-UD-Q4_K_M.gguf" (
  echo [llama_server] Downloading Gemma-4-26B-A4B model...
  curl -fSL -k -C - -o "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M\gemma-4-26B-A4B-it-UD-Q4_K_M.gguf" "https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/gemma-4-26B-A4B-it-UD-Q4_K_M.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] Gemma-4-26B-A4B model already present. )
if not exist "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M\mmproj-F32.gguf" (
  curl -fSL -k -C - -o "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M\mmproj-F32.gguf" "https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/mmproj-F32.gguf?download=true" || ( echo [warn] mmproj failed -- text-only. )
) else ( echo [llama_server] Gemma-4 mmproj already present. )
if not exist "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M\mtp-gemma-4-26B-A4B-it.gguf" (
  curl -fSL -k -C - -o "%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M\mtp-gemma-4-26B-A4B-it.gguf" "https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/mtp-gemma-4-26B-A4B-it.gguf?download=true" || ( echo [warn] MTP draft failed. )
) else ( echo [llama_server] Gemma-4 MTP draft already present. )
goto :eof

:download_gemma4_small
if not exist "%~dp0models\gemma-4-E4B-it-Q4_K_M" mkdir "%~dp0models\gemma-4-E4B-it-Q4_K_M"
if not exist "%~dp0models\gemma-4-E4B-it-Q4_K_M\gemma-4-E4B-it-Q4_K_M.gguf" (
  echo [llama_server] Downloading Gemma-4-E4B-it model...
  curl -fSL -k -C - -o "%~dp0models\gemma-4-E4B-it-Q4_K_M\gemma-4-E4B-it-Q4_K_M.gguf" "https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/resolve/main/gemma-4-E4B-it-Q4_K_M.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] Gemma-4-E4B-it model already present. )
if not exist "%~dp0models\gemma-4-E4B-it-Q4_K_M\mmproj-F16.gguf" (
  curl -fSL -k -C - -o "%~dp0models\gemma-4-E4B-it-Q4_K_M\mmproj-F16.gguf" "https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/resolve/main/mmproj-F16.gguf?download=true" || ( echo [warn] mmproj failed -- text-only. )
) else ( echo [llama_server] Gemma-4-E4B mmproj already present. )
goto :eof

:download_gemma4_e2b
if not exist "%~dp0models\gemma-4-E2B-it-Q4_K_M" mkdir "%~dp0models\gemma-4-E2B-it-Q4_K_M"
if not exist "%~dp0models\gemma-4-E2B-it-Q4_K_M\gemma-4-E2B-it-Q4_K_M.gguf" (
  echo [llama_server] Downloading Gemma-4-E2B-it model...
  curl -fSL -k -C - -o "%~dp0models\gemma-4-E2B-it-Q4_K_M\gemma-4-E2B-it-Q4_K_M.gguf" "https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/gemma-4-E2B-it-Q4_K_M.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] Gemma-4-E2B-it model already present. )
if not exist "%~dp0models\gemma-4-E2B-it-Q4_K_M\mmproj-F16.gguf" (
  curl -fSL -k -C - -o "%~dp0models\gemma-4-E2B-it-Q4_K_M\mmproj-F16.gguf" "https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/mmproj-F16.gguf?download=true" || ( echo [warn] mmproj failed -- text-only. )
) else ( echo [llama_server] Gemma-4-E2B mmproj already present. )
goto :eof

:download_qwen36
if not exist "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS" mkdir "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS"
if not exist "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS\Qwen3.6-35B-A3B-UD-IQ4_XS.gguf" (
  echo [llama_server] Downloading Qwen3.6-35B-A3B model...
  curl -fSL -k -C - -o "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS\Qwen3.6-35B-A3B-UD-IQ4_XS.gguf" "https://huggingface.co/unsloth/Qwen3.6-35B-A3B-MTP-GGUF/resolve/main/Qwen3.6-35B-A3B-UD-IQ4_XS.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] Qwen3.6-35B-A3B model already present. )
if not exist "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS\mmproj-F32.gguf" (
  curl -fSL -k -C - -o "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS\mmproj-F32.gguf" "https://huggingface.co/unsloth/Qwen3.6-35B-A3B-MTP-GGUF/resolve/main/mmproj-F32.gguf?download=true" || ( echo [warn] mmproj failed -- text-only. )
) else ( echo [llama_server] Qwen3.6 mmproj already present. )
if not exist "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS\Qwen3.6-35B-A3B-MTP-draft.gguf" (
  curl -fSL -k -C - -o "%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS\Qwen3.6-35B-A3B-MTP-draft.gguf" "https://huggingface.co/unsloth/Qwen3.6-35B-A3B-MTP-GGUF/resolve/main/Qwen3.6-35B-A3B-MTP-draft.gguf?download=true" || ( echo [warn] MTP draft failed. )
) else ( echo [llama_server] Qwen3.6 MTP draft already present. )
goto :eof

:download_lfm25_24b
if not exist "%~dp0models\LFM2.5-24B-A2B-UD-Q4_K_XL" mkdir "%~dp0models\LFM2.5-24B-A2B-UD-Q4_K_XL"
if not exist "%~dp0models\LFM2.5-24B-A2B-UD-Q4_K_XL\LFM2.5-24B-A2B-UD-Q4_K_XL.gguf" (
  echo [llama_server] Downloading LFM2.5-24B-A2B model...
  curl -fSL -k -C - -o "%~dp0models\LFM2.5-24B-A2B-UD-Q4_K_XL\LFM2.5-24B-A2B-UD-Q4_K_XL.gguf" "https://huggingface.co/unsloth/LFM2.5-24B-A2B-GGUF/resolve/main/LFM2.5-24B-A2B-UD-Q4_K_XL.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] LFM2.5-24B-A2B model already present. )
goto :eof

:download_lfm25_1_2b
if not exist "%~dp0models\LFM2.5-1.2B-Instruct-BF16.gguf" mkdir "%~dp0models\LFM2.5-1.2B-Instruct-BF16.gguf"
if not exist "%~dp0models\LFM2.5-1.2B-Instruct-BF16.gguf\LFM2.5-1.2B-Instruct-BF16.gguf" (
  echo [llama_server] Downloading LFM2.5-1.2B-Instruct model...
  curl -fSL -k -C - -o "%~dp0models\LFM2.5-1.2B-Instruct-BF16.gguf\LFM2.5-1.2B-Instruct-BF16.gguf" "https://huggingface.co/unsloth/LFM2.5-1.2B-Instruct-GGUF/resolve/main/LFM2.5-1.2B-Instruct-BF16.gguf?download=true" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] LFM2.5-1.2B-Instruct model already present. )
goto :eof

REM ===========================================================================
REM Start helpers
REM ===========================================================================
:start_ministral
set "MODEL_DIR=%~dp0models\Ministral-3-14B-Instruct-2512-Q4_K_M"
set "MM="
if exist "%MODEL_DIR%\mmproj-F16.gguf" set "MM=--mmproj "%MODEL_DIR%\mmproj-F16.gguf""
echo [llama_server] Starting llama-server (Ministral-3-14B)...
llama-server -m "%MODEL_DIR%\Ministral-3-14B-Instruct-2512-Q4_K_M.gguf" !MM! --alias ministral --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 262144 -n -1 --cache-type-k q8_0 --cache-type-v q8_0 --batch-size 512 --ubatch-size 512 --temp 0.7 --top-p 0.8 --top-k 30 --host 0.0.0.0 --port %PORT% !GPU!
exit /b

:start_devstral
set "MODEL_DIR=%~dp0models\Devstral-Small-2-24B-Instruct-2512-Q4_K_M"
set "MM="
if exist "%MODEL_DIR%\mmproj-F32.gguf" set "MM=--mmproj "%MODEL_DIR%\mmproj-F32.gguf""
echo [llama_server] Starting llama-server (Devstral-Small-2-24B)...
llama-server -m "%MODEL_DIR%\Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf" !MM! --alias devstral --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 262144 -n -1 --cache-type-k q8_0 --cache-type-v q8_0 --batch-size 1024 --ubatch-size 1024 --temp 0.7 --top-p 0.85 --top-k 40 --host 0.0.0.0 --port %PORT% !GPU!
exit /b

:start_gemma4
set "MODEL_DIR=%~dp0models\gemma-4-26B-A4B-it-UD-Q4_K_M"
set "MM="
if exist "%MODEL_DIR%\mmproj-F32.gguf" set "MM=--mmproj "%MODEL_DIR%\mmproj-F32.gguf""
set "MTP="
if exist "%MODEL_DIR%\mtp-gemma-4-26B-A4B-it.gguf" set "MTP=--spec-type draft-mtp --spec-draft-model "%MODEL_DIR%\mtp-gemma-4-26B-A4B-it.gguf""
echo [llama_server] Starting llama-server (Gemma-4-26B-A4B)...
llama-server -m "%MODEL_DIR%\gemma-4-26B-A4B-it-UD-Q4_K_M.gguf" !MM! !MTP! --alias gemma4 --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 262144 -n -1 --cache-type-k q8_0 --cache-type-v q8_0 --batch-size 1024 --ubatch-size 1024 --temp 0.7 --top-p 0.9 --top-k 50 --host 0.0.0.0 --port %PORT% !GPU!
exit /b

:start_gemma4_small
set "MODEL_DIR=%~dp0models\gemma-4-E4B-it-Q4_K_M"
set "MM="
if exist "%MODEL_DIR%\mmproj-F16.gguf" set "MM=--mmproj "%MODEL_DIR%\mmproj-F16.gguf""
echo [llama_server] Starting llama-server (Gemma-4-E4B-it)...
llama-server -m "%MODEL_DIR%\gemma-4-E4B-it-Q4_K_M.gguf" !MM! --alias gemma4_small --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 131072 -n -1 --cache-type-k q4_0 --cache-type-v q4_0 --batch-size 256 --ubatch-size 256 --temp 0.7 --top-p 0.8 --top-k 25 --host 0.0.0.0 --port %PORT% !GPU!
exit /b

:start_gemma4_e2b
set "MODEL_DIR=%~dp0models\gemma-4-E2B-it-Q4_K_M"
set "MM="
if exist "%MODEL_DIR%\mmproj-F16.gguf" set "MM=--mmproj "%MODEL_DIR%\mmproj-F16.gguf""
echo [llama_server] Starting llama-server (Gemma-4-E2B-it)...
llama-server -m "%MODEL_DIR%\gemma-4-E2B-it-Q4_K_M.gguf" !MM! --alias gemma4_e2b --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 131072 -n -1 --cache-type-k q4_0 --cache-type-v q4_0 --batch-size 256 --ubatch-size 256 --temp 1.0 --top-p 0.95 --top-k 64 --host 0.0.0.0 --port %PORT% !GPU!
exit /b

:start_qwen36
set "MODEL_DIR=%~dp0models\Qwen3.6-35B-A3B-UD-IQ4_XS"
set "MM="
if exist "%MODEL_DIR%\mmproj-F32.gguf" set "MM=--mmproj "%MODEL_DIR%\mmproj-F32.gguf""
set "MTP="
if exist "%MODEL_DIR%\Qwen3.6-35B-A3B-MTP-draft.gguf" set "MTP=--spec-type draft-mtp --spec-draft-model "%MODEL_DIR%\Qwen3.6-35B-A3B-MTP-draft.gguf""
echo [llama_server] Starting llama-server (Qwen3.6-35B-A3B)...
llama-server -m "%MODEL_DIR%\Qwen3.6-35B-A3B-UD-IQ4_XS.gguf" !MM! !MTP! --alias qwen36 --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 262144 -n -1 --cache-type-k q8_0 --cache-type-v q8_0 --batch-size 512 --ubatch-size 512 --temp 0.7 --top-p 0.9 --top-k 50 --host 0.0.0.0 --port %PORT% !GPU!
exit /b

:start_lfm25_24b
set "MODEL_DIR=%~dp0models\LFM2.5-24B-A2B-UD-Q4_K_XL"
set "MM="
echo [llama_server] Starting llama-server (LFM2.5-24B-A2B)...
llama-server -m "%MODEL_DIR%\LFM2.5-24B-A2B-UD-Q4_K_XL.gguf" !MM! --alias lfm25_24b --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 131072 -n -1 --cache-type-k q8_0 --cache-type-v q8_0 --batch-size 1024 --ubatch-size 1024 --temp 0.1 --top-p 0.1 --top-k 50 --host 0.0.0.0 --port %PORT% !GPU!
exit /b

:start_lfm25_1_2b
set "MODEL_DIR=%~dp0models\LFM2.5-1.2B-Instruct-BF16.gguf"
set "MM="
echo [llama_server] Starting llama-server (LFM2.5-1.2B-Instruct)...
llama-server -m "%MODEL_DIR%\LFM2.5-1.2B-Instruct-BF16.gguf" !MM! --alias lfm25_1_2b --jinja --reasoning-budget 0 --reasoning off --chat-template-kwargs '{"enable_thinking":false}' --flash-attn on -c 32768 -n -1 --cache-type-k q4_0 --cache-type-v q4_0 --batch-size 256 --ubatch-size 256 --temp 0.1 --top-p 0.1 --top-k 50 --host 0.0.0.0 --port %PORT% !GPU!
exit /b
