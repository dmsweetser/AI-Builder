@echo off
setlocal enabledelayedexpansion
REM ===========================================================================
REM AI-Builder — Model Script Builder (Windows)
REM Interactive: prompts for model URL, name, context size, etc.
REM Downloads llama.cpp, downloads the model, generates a reusable runner script.
REM
REM Usage:
REM   build_model_script_windows.bat                          ^
REM       interactive prompts
REM   build_model_script_windows.bat --name ^<key^> --url ^<url^>  non-interactive
REM
REM After the interview, generates scripts\run_<model_name>.bat which can be
REM re-run anytime to start the server without re-running the interview.
REM ===========================================================================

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
set "GPU="
if "%HAS_CUDA%"=="1" set "GPU=--n-gpu-layers 999"

REM ===========================================================================
REM CLI argument parsing
REM ===========================================================================
set "LEGACY_NAME="
set "LEGACY_DISPLAY="
set "LEGACY_URL="
set "LEGACY_MMPROJ_URL="
set "LEGACY_MTP_URL="
set "LEGACY_MTP_FILE="

:parse_args
if "%~1"=="" goto :parse_done
if /i "%~1"=="--name" ( set "LEGACY_NAME=%~2" & shift /1 & shift /1 & goto :parse_args )
if /i "%~1"=="--display" ( set "LEGACY_DISPLAY=%~2" & shift /1 & shift /1 & goto :parse_args )
if /i "%~1"=="--url" ( set "LEGACY_URL=%~2" & shift /1 & shift /1 & goto :parse_args )
if /i "%~1"=="--mmproj-url" ( set "LEGACY_MMPROJ_URL=%~2" & shift /1 & shift /1 & goto :parse_args )
if /i "%~1"=="--mtp-url" ( set "LEGACY_MTP_URL=%~2" & shift /1 & shift /1 & goto :parse_args )
if /i "%~1"=="--mtp-file" ( set "LEGACY_MTP_FILE=%~2" & shift /1 & shift /1 & goto :parse_args )
echo [error] Unknown option: %~1
exit /b 1
:parse_done

REM ===========================================================================
REM Install llama.cpp if missing
REM ===========================================================================
if exist "%LLAMA_DIR%\llama-server.exe" goto :after_install

if "%HAS_CUDA%"=="1" (
  if exist "C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13" (
    curl -fSL -k -o "%TEMP%\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cuda-13.5-x64.zip"
    curl -fSL -k -o "%TEMP%\cudart.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b13802/cudart-llama-bin-win-cuda-13.5-x64.zip"
  ) else (
    curl -fSL -k -o "%TEMP%\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cuda-12.4-x64.zip"
    curl -fSL -k -o "%TEMP%\cudart.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b13802/cudart-llama-bin-win-cuda-12.4-x64.zip"
  )
) else (
  curl -fSL -k -o "%TEMP%\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cpu-x64.zip"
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

:after_install

REM ===========================================================================
REM Legacy mode: single model from --name + --url (no prompts, all defaults)
REM ===========================================================================
if defined LEGACY_NAME if defined LEGACY_URL goto :legacy_mode

REM ===========================================================================
REM Interactive interview
REM ===========================================================================
echo [llama_server] Model Script Builder (Windows)
echo.

set /p "LEGACY_NAME=Model key (lowercase, e.g. mistral7b): "
if not defined LEGACY_NAME ( echo [error] Model key is required. & exit /b 1 )
set "LEGACY_DISPLAY=%LEGACY_NAME%"
set /p "LEGACY_DISPLAY=Display name (e.g. Mistral 7B Instruct) [%LEGACY_NAME%]: "
if not defined LEGACY_DISPLAY set "LEGACY_DISPLAY=%LEGACY_NAME%"

set /p "LEGACY_URL=GGUF model URL: "
if not defined LEGACY_URL ( echo [error] Model URL is required. & exit /b 1 )
REM Strip @url:` prefix, trailing backtick, and surrounding whitespace (internal URI scheme)
for /f "delims=" %%A in ('powershell -NoProfile -Command "[Console]::OutputEncoding=[Text.UTF8Encoding]::UTF8; $s='!LEGACY_URL!'; $s=$s.Trim(); if($s -match '^@url:`?'){$s=$s.Substring($s.IndexOf(':')+1).Trim(); $s=$s.TrimStart('`').TrimEnd('`')} $s" 2^>nul') do set "LEGACY_URL=%%A"
if not defined LEGACY_URL ( echo [error] Model URL is required. & exit /b 1 )

set /p "LEGACY_MMPROJ_URL=mmproj URL (press Enter to skip): "
set /p "LEGACY_MTP_URL=MTP draft URL (press Enter to skip): "
REM Strip @url: prefix from optional URLs
if defined LEGACY_MMPROJ_URL (
  for /f "delims=" %%A in ('powershell -NoProfile -Command "[Console]::OutputEncoding=[Text.UTF8Encoding]::UTF8; $s='!LEGACY_MMPROJ_URL!'; $s=$s.Trim(); if($s -match '^@url:`?'){$s=$s.Substring($s.IndexOf(':')+1).Trim(); $s=$s.TrimStart('`').TrimEnd('`')} $s" 2^>nul') do set "LEGACY_MMPROJ_URL=%%A"
)
if defined LEGACY_MTP_URL (
  for /f "delims=" %%A in ('powershell -NoProfile -Command "[Console]::OutputEncoding=[Text.UTF8Encoding]::UTF8; $s='!LEGACY_MTP_URL!'; $s=$s.Trim(); if($s -match '^@url:`?'){$s=$s.Substring($s.IndexOf(':')+1).Trim(); $s=$s.TrimStart('`').TrimEnd('`')} $s" 2^>nul') do set "LEGACY_MTP_URL=%%A"
)

echo.
echo === Server Parameters ===
set /p "CONTEXT=Context size [262144]: "
if not defined CONTEXT set "CONTEXT=262144"
set /p "TEMP=Temperature [0.7]: "
if not defined TEMP set "TEMP=0.7"
set /p "TOP_P=Top-p [0.8]: "
if not defined TOP_P set "TOP_P=0.8"
set /p "TOP_K=Top-k [50]: "
if not defined TOP_K set "TOP_K=50"
set /p "CACHE_TYPE_K=KV cache type (k) [q8_0]: "
if not defined CACHE_TYPE_K set "CACHE_TYPE_K=q8_0"
set /p "CACHE_TYPE_V=KV cache type (v) [q8_0]: "
if not defined CACHE_TYPE_V set "CACHE_TYPE_V=q8_0"
set /p "BATCH_SIZE=Batch size [512]: "
if not defined BATCH_SIZE set "BATCH_SIZE=512"
set /p "UBATCH_SIZE=Micro-batch size [512]: "
if not defined UBATCH_SIZE set "UBATCH_SIZE=512"
set /p "MIN_P=Min-p (optional, press Enter to skip): "
set /p "REPEAT_PENALTY=Repeat penalty (optional, press Enter to skip): "
set /p "HOST=Host [0.0.0.0]: "
if not defined HOST set "HOST=0.0.0.0"
set /p "REASONING=Reasoning mode [off]: "
if not defined REASONING set "REASONING=off"
set /p "REASONING_BUDGET=Reasoning budget (tokens) [0]: "
if not defined REASONING_BUDGET set "REASONING_BUDGET=0"
set /p "ENABLE_THINKING=Enable thinking tags [false]: "
if not defined ENABLE_THINKING set "ENABLE_THINKING=false"
set /p "FLASH_ATTN=Flash attention [on]: "
if not defined FLASH_ATTN set "FLASH_ATTN=on"

REM ===========================================================================
REM Download model + start server (shared code for both paths)
REM ===========================================================================
echo [llama_server] Downloading model...

REM Auto-detect filenames
for %%F in ("%LEGACY_URL%") do set "MODEL_FILE=%%~nxF"
set "MODEL_FILE=!MODEL_FILE:?=!"
set "MMPROJ_FILE="
if defined LEGACY_MMPROJ_URL (
  for %%F in ("%LEGACY_MMPROJ_URL%") do set "MMPROJ_FILE=%%~nxF"
  set "MMPROJ_FILE=!MMPROJ_FILE:?=!"
)
set "MTP_FILE="
if not defined LEGACY_MTP_FILE if defined LEGACY_MTP_URL (
  for %%F in ("%LEGACY_MTP_URL%") do set "MTP_FILE=%%~nxF"
  set "MTP_FILE=!MTP_FILE:?=!"
)

REM Auto-derive model name and display from filename if not specified
if not defined LEGACY_NAME (
  for %%F in ("%MODEL_FILE%") do set "_base=%%~nF"
  set "_base=!_base:.gguf=& set "_base=!_base:.bin=!& set "_base=!_base: =_!"
  set "LEGACY_NAME=!_base!"
  set "LEGACY_DISPLAY=!_base!"
)
if not defined LEGACY_DISPLAY set "LEGACY_DISPLAY=!LEGACY_NAME!"

set "MODEL_DIR=%~dp0models\%LEGACY_NAME%"
if not exist "%MODEL_DIR%" mkdir "%MODEL_DIR%"

if not exist "%MODEL_DIR%\%MODEL_FILE%" (
  echo [llama_server] Downloading %LEGACY_DISPLAY% model...
  curl -fSL -k -C - -o "%MODEL_DIR%\%MODEL_FILE%" "%LEGACY_URL%" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] %LEGACY_DISPLAY% model already present. )

if defined LEGACY_MMPROJ_URL (
  if not exist "%MODEL_DIR%\%MMPROJ_FILE%" (
    curl -fSL -k -C - -o "%MODEL_DIR%\%MMPROJ_FILE%" "%LEGACY_MMPROJ_URL%" 2>nul || ( echo [llama_server] %LEGACY_DISPLAY% mmproj not available — text-only. )
  ) else ( echo [llama_server] mmproj already present: %MMPROJ_FILE% )
)

if defined LEGACY_MTP_URL (
  if not exist "%MODEL_DIR%\%MTP_FILE%" (
    curl -fSL -k -C - -o "%MODEL_DIR%\%MTP_FILE%" "%LEGACY_MTP_URL%" 2>nul || ( echo [llama_server] %LEGACY_DISPLAY% MTP draft not available. )
  ) else ( echo [llama_server] MTP draft already present: %MTP_FILE% )
)

REM ===========================================================================
REM Generate the reusable runner script
REM ===========================================================================
set "RUNNER_FILE=%~dp0run_%LEGACY_NAME%.bat"
echo Generating reusable runner: !RUNNER_FILE!

(
echo @echo off
echo setlocal enabledelayedexpansion
echo REM ===========================================================================
echo REM AI-Builder — Reusable Model Runner (generated by build_model_script_windows.bat)
echo REM This script is idempotent: llama.cpp and model downloads are skipped if
echo REM already present. Just re-run this script to start the server.
echo REM ===========================================================================
echo.
echo cd /d ^"%%~dp0^" || ( echo [error] Could not cd. ^& exit /b 1 )
echo.
echo REM --- GPU detection (baked in at generation time) ---
echo set "HAS_CUDA=%HAS_CUDA%"
echo set "LLAMA_DIR=%%~dp0llama.cpp-bin"
echo set "GPU="
echo if ^"%%HAS_CUDA%%%%"==^"1^^" set ^"GPU=--n-gpu-layers 999^^"
echo.
echo REM --- Install llama.cpp if missing (idempotent) ---
echo if not exist ^"%%LLAMA_DIR%%\llama-server.exe^^" goto :install_llamacpp
echo goto :after_install
echo.
echo :install_llamacpp
echo if ^"%%HAS_CUDA%%%%"==^"1^^" (
echo   if exist ^"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13^^" (
echo     curl -fSL -k -o ^"%%TEMP%%\llama.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cuda-13.5-x64.zip^"
echo     curl -fSL -k -o ^"%%TEMP%%\cudart.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/cudart-llama-bin-win-cuda-13.5-x64.zip^"
echo   ) else (
echo     curl -fSL -k -o ^"%%TEMP%%\llama.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cuda-12.4-x64.zip^"
echo     curl -fSL -k -o ^"%%TEMP%%\cudart.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/cudart-llama-bin-win-cuda-12.4-x64.zip^"
echo   )
echo ) else (
echo   curl -fSL -k -o ^"%%TEMP%%\llama.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cpu-x64.zip^"
echo ) || ( echo [error] Download failed. ^& exit /b 1 )
echo.
echo if not exist ^"%%LLAMA_DIR%%%\" mkdir ^"%%LLAMA_DIR%%%\"
echo tar -xf ^"%%TEMP%%\llama.zip^" -C ^"%%TEMP%%%\" 2>nul
echo if errorlevel 1 (
echo   for %%P in (^"%%ProgramFiles%%\PowerShell\7\pwsh.exe^" ^"%%ProgramFiles%%\PowerShell\PowerShell\7\pwsh.exe^" ^"%%ProgramFiles%%\PowerShell\6\pwsh.exe^"^) do (
echo     if exist ^"%%~P^^" ( ^"%%~P^^" -NoProfile -Command ^"Expand-Archive -LiteralPath '%%TEMP%%\llama.zip' -DestinationPath '%%TEMP%%' -Force^" ^&^& goto :llama_copied )
echo   )
echo   if exist ^"%%ProgramFiles%%\7-Zip\7z.exe^" ( ^"%%ProgramFiles%%\7-Zip\7z.exe^" x ^"%%TEMP%%\llama.zip^" -o^"%%TEMP%%%\" -y ^>nul 2^>^&1 ^&^& goto :llama_copied )
echo   echo [error] Extract failed. ^& exit /b 1
echo )
echo :llama_copied
echo for /d %%D in (^"%%TEMP%%\llama-*^"^) do ( if exist ^"%%D\llama-server.exe^" xcopy ^"%%D\*^" ^"%%LLAMA_DIR%%\^" /E /I /Y ^>nul 2^>^&1 )
echo if not exist ^"%%LLAMA_DIR%%\llama-server.exe^" if exist ^"%%TEMP%%\llama-server.exe^" xcopy ^"%%TEMP%%\*^" ^"%%LLAMA_DIR%%\^" /E /I /Y ^>nul 2^>^&1
echo.
echo if ^"%%HAS_CUDA%%%%"==^"1^^" if exist ^"%%TEMP%%\cudart.zip^" (
echo   tar -xf ^"%%TEMP%%\cudart.zip^" -C ^"%%TEMP%%%\" 2>nul
echo   for /d %%D in (^"%%TEMP%%\cudart-*^"^) do xcopy ^"%%D\*.dll^" ^"%%LLAMA_DIR%%\^" /Y ^>nul 2^>^&1
echo   if exist ^"%%TEMP%%\*.dll^" xcopy ^"%%TEMP%%\*.dll^" ^"%%LLAMA_DIR%%\^" /Y ^>nul 2^>^&1
echo   echo [llama_server] CUDA runtime libraries installed.
echo )
echo del /q ^"%%TEMP%%\llama.zip^" ^"%%TEMP%%\cudart.zip^" ^>nul 2^>^&1
echo if not exist ^"%%LLAMA_DIR%%\llama-server.exe^" ( echo [error] llama-server.exe not found. ^& exit /b 1 )
echo echo [llama_server] llama-server installed.
echo.
echo :after_install
echo.
echo REM --- Model parameters (baked in at generation time) ---
echo set "MODEL_NAME=%LEGACY_NAME%"
echo set "MODEL_URL=!LEGACY_URL:?=!"
echo set "DISPLAY_NAME=%LEGACY_DISPLAY%"
echo set "MODEL_FILE=%MODEL_FILE%"
echo set "MMPROJ_FILE=%MMPROJ_FILE%"
echo set "MMPROJ_URL=!LEGACY_MMPROJ_URL:?=!"
echo set "MTP_FILE=%MTP_FILE%"
echo set "MTP_URL=!LEGACY_MTP_URL:?=!"
echo set "CONTEXT=%CONTEXT%"
echo set "TEMP=%TEMP%"
echo set "TOP_P=%TOP_P%"
echo set "TOP_K=%TOP_K%"
echo set "CACHE_TYPE_K=%CACHE_TYPE_K%"
echo set "CACHE_TYPE_V=%CACHE_TYPE_V%"
echo set "BATCH_SIZE=%BATCH_SIZE%"
echo set "UBATCH_SIZE=%UBATCH_SIZE%"
echo set "HOST=%HOST%"
echo set "REASONING=%REASONING%"
echo set "REASONING_BUDGET=%REASONING_BUDGET%"
echo set "ENABLE_THINKING=%ENABLE_THINKING%"
echo set "FLASH_ATTN=%FLASH_ATTN%"
echo set "MIN_P=%MIN_P%"
echo set "REPEAT_PENALTY=%REPEAT_PENALTY%"
echo.
echo REM --- Download model (idempotent) ---
echo set "MODEL_DIR=%%~dp0models\%%MODEL_NAME%%"
echo if not exist ^"%%MODEL_DIR%%%\" mkdir ^"%%MODEL_DIR%%%\"
echo.
echo if not exist ^"%%MODEL_DIR%%\%%MODEL_FILE%%%\" (
echo   echo [llama_server] Downloading %%DISPLAY_NAME%% model...
echo   curl -fSL -k -C - -o ^"%%MODEL_DIR%%\%%MODEL_FILE%%%\" ^"%%MODEL_URL%%%\" || ( echo [error] Model download failed. ^& exit /b 1 )
echo ) else ( echo [llama_server] %%DISPLAY_NAME%% model already present. )
echo.
echo if defined MMPROJ_URL (
echo   if not exist ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%%\" (
echo     curl -fSL -k -C - -o ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%%\" ^"%%MMPROJ_URL%%%\" 2^>nul || ( echo [llama_server] %%DISPLAY_NAME%% mmproj not available — text-only. )
echo   ) else ( echo [llama_server] mmproj already present: %%MMPROJ_FILE%% )
echo )
echo.
echo if defined MTP_URL (
echo   if not exist ^"%%MODEL_DIR%%\%%MTP_FILE%%%\" (
echo     curl -fSL -k -C - -o ^"%%MODEL_DIR%%\%%MTP_FILE%%%\" ^"%%MTP_URL%%%\" 2^>nul || ( echo [llama_server] %%DISPLAY_NAME%% MTP draft not available. )
echo   ) else ( echo [llama_server] MTP draft already present: %%MTP_FILE%% )
echo )
echo.
echo REM --- Start server ---
echo echo [llama_server] Starting llama-server (%%DISPLAY_NAME%%)...
echo.
echo set "MM="
echo if defined MMPROJ_FILE if exist ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%%\" set ^"MM=--mmproj ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%%"^"
echo set "MTP="
echo if defined MTP_FILE if exist ^"%%MODEL_DIR%%\%%MTP_FILE%%%\" set ^"MTP=--spec-type draft-mtp --spec-draft-model ^"%%MODEL_DIR%%\%%MTP_FILE%%%"^"
echo set "MIN_P_ARG="
echo if defined MIN_P set ^"MIN_P_ARG=--min-p %%MIN_P%%^"
echo set "RP_ARG="
echo if defined REPEAT_PENALTY set ^"RP_ARG=--repeat-penalty %%REPEAT_PENALTY%%^"
echo.
echo %%LLAMA_DIR%%\llama-server -m ^"%%MODEL_DIR%%\%%MODEL_FILE%%%\" !MM! !MTP! --alias %%MODEL_NAME%% --jinja --reasoning-budget %%REASONING_BUDGET%% --reasoning %%REASONING%% --chat-template-kwargs ^"{\\"enable_thinking\\":!ENABLE_THINKING!}^" --flash-attn %%FLASH_ATTN%% -c %%CONTEXT%% -n -1 --cache-type-k %%CACHE_TYPE_K%% --cache-type-v %%CACHE_TYPE_V%% --batch-size %%BATCH_SIZE%% --ubatch-size %%UBATCH_SIZE%% --temp %%TEMP%% --top-p %%TOP_P%% --top-k %%TOP_K%% --host %%HOST%% --port 8080 !GPU! !MIN_P_ARG! !RP_ARG!
echo.
exit /b
) > "!RUNNER_FILE!"

echo.
echo To start this model in the future, just run:
echo   run_%LEGACY_NAME%.bat
echo.

REM Start the server now (first run)
echo [llama_server] Starting llama-server (%LEGACY_DISPLAY%)...
goto :skip

REM ===========================================================================
REM Legacy mode: single model from --name + --url (no prompts, all defaults)
REM ===========================================================================
:legacy_mode
echo [llama_server] Legacy mode: building single model script.

set "DISPLAY_NAME=%LEGACY_DISPLAY%"
if not defined DISPLAY_NAME set "DISPLAY_NAME=%LEGACY_NAME%"
set "MODEL_URL=%LEGACY_URL%"
set "MMPROJ_URL=%LEGACY_MMPROJ_URL%"
set "MTP_URL=%LEGACY_MTP_URL%"
set "MTP_FILE=%LEGACY_MTP_FILE%"

REM Auto-detect filenames
for %%F in ("%MODEL_URL%") do set "MODEL_FILE=%%~nxF"
set "MODEL_FILE=!MODEL_FILE:?=!"
set "MMPROJ_FILE="
if defined MMPROJ_URL (
  for %%F in ("%MMPROJ_URL%") do set "MMPROJ_FILE=%%~nxF"
  set "MMPROJ_FILE=!MMPROJ_FILE:?=!"
)
if not defined MTP_FILE if defined MTP_URL (
  for %%F in ("%MTP_URL%") do set "MTP_FILE=%%~nxF"
  set "MTP_FILE=!MTP_FILE:?=!"
)

REM Auto-derive model name and display from filename if not specified
if not defined LEGACY_NAME (
  for %%F in ("%MODEL_FILE%") do set "_base=%%~nF"
  set "_base=!_base:.gguf=& set "_base=!_base:.bin=!& set "_base=!_base: =_!"
  set "LEGACY_NAME=!_base!"
  set "LEGACY_DISPLAY=!_base!"
)
if not defined LEGACY_DISPLAY set "LEGACY_DISPLAY=!LEGACY_NAME!"

REM Defaults (legacy mode)
set "CONTEXT=262144"
set "TEMP=0.7"
set "TOP_P=0.8"
set "TOP_K=50"
set "CACHE_TYPE_K=q8_0"
set "CACHE_TYPE_V=q8_0"
set "BATCH_SIZE=512"
set "UBATCH_SIZE=512"
set "HOST=0.0.0.0"
set "REASONING=off"
set "REASONING_BUDGET=0"
set "ENABLE_THINKING=false"
set "FLASH_ATTN=on"
set "MIN_P="
set "REPEAT_PENALTY="

set "MODEL_DIR=%~dp0models\%LEGACY_NAME%"
if not exist "%MODEL_DIR%" mkdir "%MODEL_DIR%"

if not exist "%MODEL_DIR%\%MODEL_FILE%" (
  echo [llama_server] Downloading %DISPLAY_NAME% model...
  curl -fSL -k -C - -o "%MODEL_DIR%\%MODEL_FILE%" "%MODEL_URL%" || ( echo [error] Model download failed. & exit /b 1 )
) else ( echo [llama_server] %DISPLAY_NAME% model already present. )

if defined MMPROJ_URL (
  if not exist "%MODEL_DIR%\%MMPROJ_FILE%" (
    curl -fSL -k -C - -o "%MODEL_DIR%\%MMPROJ_FILE%" "%MMPROJ_URL%" 2>nul || ( echo [llama_server] %DISPLAY_NAME% mmproj not available — text-only. )
  ) else ( echo [llama_server] mmproj already present: %MMPROJ_FILE% )
)

if defined MTP_URL (
  if not exist "%MODEL_DIR%\%MTP_FILE%" (
    curl -fSL -k -C - -o "%MODEL_DIR%\%MTP_FILE%" "%MTP_URL%" 2>nul || ( echo [llama_server] %DISPLAY_NAME% MTP draft not available. )
  ) else ( echo [llama_server] MTP draft already present: %MTP_FILE% )
)

REM ===========================================================================
REM Generate the reusable runner script
REM ===========================================================================
set "RUNNER_FILE=%~dp0run_%LEGACY_NAME%.bat"
echo Generating reusable runner: !RUNNER_FILE!

(
echo @echo off
echo setlocal enabledelayedexpansion
echo REM ===========================================================================
echo REM AI-Builder — Reusable Model Runner (generated by build_model_script_windows.bat)
echo REM This script is idempotent: llama.cpp and model downloads are skipped if
echo REM already present. Just re-run this script to start the server.
echo REM ===========================================================================
echo.
echo cd /d ^"%%~dp0^" || ( echo [error] Could not cd. ^& exit /b 1 )
echo.
echo REM --- GPU detection (baked in at generation time) ---
echo set "HAS_CUDA=%HAS_CUDA%"
echo set "LLAMA_DIR=%%~dp0llama.cpp-bin"
echo set "GPU="
echo if ^"%%HAS_CUDA%%%%"==^"1^^" set ^"GPU=--n-gpu-layers 999^^"
echo.
echo REM --- Install llama.cpp if missing (idempotent) ---
echo if not exist ^"%%LLAMA_DIR%%\llama-server.exe^^" goto :install_llamacpp
echo goto :after_install
echo.
echo :install_llamacpp
echo if ^"%%HAS_CUDA%%%%"==^"1^^" (
echo   if exist ^"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13^^" (
echo     curl -fSL -k -o ^"%%TEMP%%\llama.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cuda-13.5-x64.zip^"
echo     curl -fSL -k -o ^"%%TEMP%%\cudart.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/cudart-llama-bin-win-cuda-13.5-x64.zip^"
echo   ) else (
echo     curl -fSL -k -o ^"%%TEMP%%\llama.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cuda-12.4-x64.zip^"
echo     curl -fSL -k -o ^"%%TEMP%%\cudart.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/cudart-llama-bin-win-cuda-12.4-x64.zip^"
echo   )
echo ) else (
echo   curl -fSL -k -o ^"%%TEMP%%\llama.zip^" ^"https://github.com/ggml-org/llama.cpp/releases/download/b13802/llama-b13802-bin-win-cpu-x64.zip^"
echo ) || ( echo [error] Download failed. ^& exit /b 1 )
echo.
echo if not exist ^"%%LLAMA_DIR%%\" mkdir ^"%%LLAMA_DIR%%\"
echo tar -xf ^"%%TEMP%%\llama.zip^" -C ^"%%TEMP%%\" 2>nul
echo if errorlevel 1 (
echo   for %%P in (^"%%ProgramFiles%%\PowerShell\7\pwsh.exe^" ^"%%ProgramFiles%%\PowerShell\PowerShell\7\pwsh.exe^" ^"%%ProgramFiles%%\PowerShell\6\pwsh.exe^"^) do (
echo     if exist ^"%%~P^^" ( ^"%%~P^^" -NoProfile -Command ^"Expand-Archive -LiteralPath '%%TEMP%%\llama.zip' -DestinationPath '%%TEMP%%' -Force^" ^&^& goto :llama_copied )
echo   )
echo   if exist ^"%%ProgramFiles%%\7-Zip\7z.exe^" ( ^"%%ProgramFiles%%\7-Zip\7z.exe^" x ^"%%TEMP%%\llama.zip^" -o^"%%TEMP%%\" -y ^>nul 2^>^&1 ^&^& goto :llama_copied )
echo   echo [error] Extract failed. ^& exit /b 1
echo )
echo :llama_copied
echo for /d %%D in (^"%%TEMP%%\llama-*^"^) do ( if exist ^"%%D\llama-server.exe^" xcopy ^"%%D\*^" ^"%%LLAMA_DIR%%\" /E /I /Y ^>nul 2^>^&1 )
echo if not exist ^"%%LLAMA_DIR%%\llama-server.exe^" if exist ^"%%TEMP%%\llama-server.exe^" xcopy ^"%%TEMP%%\*^" ^"%%LLAMA_DIR%%\" /E /I /Y ^>nul 2^>^&1
echo.
echo if ^"%%HAS_CUDA%%%%"==^"1^^" if exist ^"%%TEMP%%\cudart.zip^" (
echo   tar -xf ^"%%TEMP%%\cudart.zip^" -C ^"%%TEMP%%\" 2>nul
echo   for /d %%D in (^"%%TEMP%%\cudart-*^"^) do xcopy ^"%%D\*.dll^" ^"%%LLAMA_DIR%%\" /Y ^>nul 2^>^&1
echo   if exist ^"%%TEMP%%\*.dll^" xcopy ^"%%TEMP%%\*.dll^" ^"%%LLAMA_DIR%%\" /Y ^>nul 2^>^&1
echo   echo [llama_server] CUDA runtime libraries installed.
echo )
echo del /q ^"%%TEMP%%\llama.zip^" ^"%%TEMP%%\cudart.zip^" ^>nul 2^>^&1
echo if not exist ^"%%LLAMA_DIR%%\llama-server.exe^" ( echo [error] llama-server.exe not found. ^& exit /b 1 )
echo echo [llama_server] llama-server installed.
echo.
echo :after_install
echo.
echo REM --- Model parameters (baked in at generation time) ---
echo set "MODEL_NAME=%LEGACY_NAME%"
echo set "MODEL_URL=!LEGACY_URL:?=!"
echo set "DISPLAY_NAME=%DISPLAY_NAME%"
echo set "MODEL_FILE=%MODEL_FILE%"
echo set "MMPROJ_FILE=%MMPROJ_FILE%"
echo set "MMPROJ_URL=!LEGACY_MMPROJ_URL:?=!"
echo set "MTP_FILE=%MTP_FILE%"
echo set "MTP_URL=!LEGACY_MTP_URL:?=!"
echo set "CONTEXT=%CONTEXT%"
echo set "TEMP=%TEMP%"
echo set "TOP_P=%TOP_P%"
echo set "TOP_K=%TOP_K%"
echo set "CACHE_TYPE_K=%CACHE_TYPE_K%"
echo set "CACHE_TYPE_V=%CACHE_TYPE_V%"
echo set "BATCH_SIZE=%BATCH_SIZE%"
echo set "UBATCH_SIZE=%UBATCH_SIZE%"
echo set "HOST=%HOST%"
echo set "REASONING=%REASONING%"
echo set "REASONING_BUDGET=%REASONING_BUDGET%"
echo set "ENABLE_THINKING=%ENABLE_THINKING%"
echo set "FLASH_ATTN=%FLASH_ATTN%"
echo set "MIN_P=%MIN_P%"
echo set "REPEAT_PENALTY=%REPEAT_PENALTY%"
echo.
echo REM --- Download model (idempotent) ---
echo set "MODEL_DIR=%%~dp0models\%%MODEL_NAME%%"
echo if not exist ^"%%MODEL_DIR%%\" mkdir ^"%%MODEL_DIR%%\"
echo.
echo if not exist ^"%%MODEL_DIR%%\%%MODEL_FILE%%\" (
echo   echo [llama_server] Downloading %%DISPLAY_NAME%% model...
echo   curl -fSL -k -C - -o ^"%%MODEL_DIR%%\%%MODEL_FILE%%\" ^"%%MODEL_URL%%\" || ( echo [error] Model download failed. ^& exit /b 1 )
echo ) else ( echo [llama_server] %%DISPLAY_NAME%% model already present. )
echo.
echo if defined MMPROJ_URL (
echo   if not exist ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%\" (
echo     curl -fSL -k -C - -o ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%\" ^"%%MMPROJ_URL%%\" 2^>nul || ( echo [llama_server] %%DISPLAY_NAME%% mmproj not available — text-only. )
echo   ) else ( echo [llama_server] mmproj already present: %%MMPROJ_FILE%% )
echo )
echo.
echo if defined MTP_URL (
echo   if not exist ^"%%MODEL_DIR%%\%%MTP_FILE%%\" (
echo     curl -fSL -k -C - -o ^"%%MODEL_DIR%%\%%MTP_FILE%%\" ^"%%MTP_URL%%\" 2^>nul || ( echo [llama_server] %%DISPLAY_NAME%% MTP draft not available. )
echo   ) else ( echo [llama_server] MTP draft already present: %%MTP_FILE%% )
echo )
echo.
echo REM --- Start server ---
echo echo [llama_server] Starting llama-server (%%DISPLAY_NAME%%)...
echo.
echo set "MM="
echo if defined MMPROJ_FILE if exist ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%\" set ^"MM=--mmproj ^"%%MODEL_DIR%%\%%MMPROJ_FILE%%\"^"
echo set "MTP="
echo if defined MTP_FILE if exist ^"%%MODEL_DIR%%\%%MTP_FILE%%\" set ^"MTP=--spec-type draft-mtp --spec-draft-model ^"%%MODEL_DIR%%\%%MTP_FILE%%\"^"
echo set "MIN_P_ARG="
echo if defined MIN_P set ^"MIN_P_ARG=--min-p %%MIN_P%%^"
echo set "RP_ARG="
echo if defined REPEAT_PENALTY set ^"RP_ARG=--repeat-penalty %%REPEAT_PENALTY%%^"
echo.
echo %%LLAMA_DIR%%\llama-server -m ^"%%MODEL_DIR%%\%%MODEL_FILE%%\" !MM! !MTP! --alias %%MODEL_NAME%% --jinja --reasoning-budget %%REASONING_BUDGET%% --reasoning %%REASONING%% --chat-template-kwargs ^"{\\"enable_thinking\\":!ENABLE_THINKING!}^" --flash-attn %%FLASH_ATTN%% -c %%CONTEXT%% -n -1 --cache-type-k %%CACHE_TYPE_K%% --cache-type-v %%CACHE_TYPE_V%% --batch-size %%BATCH_SIZE%% --ubatch-size %%UBATCH_SIZE%% --temp %%TEMP%% --top-p %%TOP_P%% --top-k %%TOP_K%% --host %%HOST%% --port 8080 !GPU! !MIN_P_ARG! !RP_ARG!
echo.
exit /b
) > "!RUNNER_FILE!"

echo.
echo To start this model in the future, just run:
echo   run_%LEGACY_NAME%.bat
echo.

echo [llama_server] Starting llama-server (%DISPLAY_NAME%)...

set "MM="
if defined MMPROJ_FILE if exist "%MODEL_DIR%\%MMPROJ_FILE%" set "MM=--mmproj "%MODEL_DIR%\%MMPROJ_FILE%""
set "MTP="
if defined MTP_FILE if exist "%MODEL_DIR%\%MTP_FILE%" set "MTP=--spec-type draft-mtp --spec-draft-model "%MODEL_DIR%\%MTP_FILE%""
set "MIN_P_ARG="
if defined MIN_P set "MIN_P_ARG=--min-p %MIN_P%"
set "RP_ARG="
if defined REPEAT_PENALTY set "RP_ARG=--repeat-penalty %REPEAT_PENALTY%"

%LLAMA_DIR%\llama-server -m "%MODEL_DIR%\%MODEL_FILE%" !MM! !MTP! --alias %LEGACY_NAME% --jinja --reasoning-budget %REASONING_BUDGET% --reasoning %REASONING% --chat-template-kwargs "{\"enable_thinking\":!ENABLE_THINKING!}" --flash-attn %FLASH_ATTN% -c %CONTEXT% -n -1 --cache-type-k %CACHE_TYPE_K% --cache-type-v %CACHE_TYPE_V% --batch-size %BATCH_SIZE% --ubatch-size %UBATCH_SIZE% --temp %TEMP% --top-p %TOP_P% --top-k %TOP_K% --host %HOST% --port 8080 !GPU! !MIN_P_ARG! !RP_ARG!

exit /b

:skip
