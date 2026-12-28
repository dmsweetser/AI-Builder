#!/usr/bin/env python3
"""
AI-Builder — Model Script Builder
Generates a self-contained llama.cpp model runner script for the host OS.

Usage:
  python build_model_script.py                          # interactive prompts
  python build_model_script.py --name mymodel --url ... # non-interactive
"""

import os
import sys
import argparse
import platform
import textwrap
from pathlib import Path

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
DEFAULTS = {
    "context": "262144",
    "temp": "0.7",
    "top_p": "0.8",
    "top_k": "50",
    "cache_type_k": "q8_0",
    "cache_type_v": "q8_0",
    "batch_size": "512",
    "ubatch_size": "512",
    "host": "0.0.0.0",
    "port": "8080",
    "llamacpp_tag": "b12387",
    "reasoning": "off",
    "reasoning_budget": "0",
    "enable_thinking": "false",
    "flash_attention": "on",
}

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(description="Generate a self-contained llama.cpp model runner script.")
    p.add_argument("--name", help="Model key (lowercase, e.g. mistral7b)")
    p.add_argument("--display", help="Display name (e.g. Mistral 7B Instruct)")
    p.add_argument("--url", help="GGUF model URL")
    p.add_argument("--mmproj-url", help="mmproj URL (optional)")
    p.add_argument("--mtp-url", help="MTP draft URL (optional)")
    p.add_argument("--mtp-file", help="MTP draft filename (auto-detected from URL if omitted)")
    p.add_argument("--context", default=DEFAULTS["context"])
    p.add_argument("--temp", default=DEFAULTS["temp"])
    p.add_argument("--top-p", default=DEFAULTS["top_p"])
    p.add_argument("--top-k", default=DEFAULTS["top_k"])
    p.add_argument("--cache-k", default=DEFAULTS["cache_type_k"])
    p.add_argument("--cache-v", default=DEFAULTS["cache_type_v"])
    p.add_argument("--batch", default=DEFAULTS["batch_size"])
    p.add_argument("--ubatch", default=DEFAULTS["ubatch_size"])
    p.add_argument("--min-p", default=None)
    p.add_argument("--repeat-penalty", default=None)
    p.add_argument("--host", default=DEFAULTS["host"])
    p.add_argument("--port", default=DEFAULTS["port"])
    p.add_argument("--llamacpp", default=DEFAULTS["llamacpp_tag"])
    p.add_argument("--reasoning", default=DEFAULTS["reasoning"])
    p.add_argument("--reasoning-budget", default=DEFAULTS["reasoning_budget"])
    p.add_argument("--enable-thinking", default=DEFAULTS["enable_thinking"])
    p.add_argument("--flash-attn", default=DEFAULTS["flash_attention"])
    p.add_argument("--output", help="Output directory (default: ./models/<name>)")
    return p.parse_args()

# ---------------------------------------------------------------------------
# Interactive prompts
# ---------------------------------------------------------------------------
def prompt(text, default=None):
    if default is not None:
        return input(f"{text} [{default}]: ").strip() or default
    return input(text).strip()

def interactive(args):
    # Skip interactive mode if all required fields are already set
    if args.name and args.display and args.url:
        return

    if not args.name:
        args.name = prompt("Model key (lowercase, e.g. mistral7b)")
    if not args.display:
        args.display = prompt("Display name (e.g. Mistral 7B Instruct)")
    if not args.url:
        args.url = prompt("GGUF model URL")
    # Optional fields: only prompt if truly unset (None)
    if args.mmproj_url is None:
        args.mmproj_url = prompt("mmproj URL (press Enter to skip)", "")
    if args.mtp_url is None:
        args.mtp_url = prompt("MTP draft URL (press Enter to skip)", "")
    if not args.mtp_file and args.mtp_url:
        args.mtp_file = os.path.basename(args.mtp_url).split("?")[0]

    print()
    print("=== Server Parameters ===")
    for key, default in DEFAULTS.items():
        arg_name = key.replace("_", "-")
        current = getattr(args, arg_name, None)
        if current is None:
            setattr(args, arg_name, prompt(f"{arg_name.replace('-', ' ').title()} [{default}]", default))
    if args.min_p is None:
        args.min_p = prompt("Min-p (optional, press Enter to skip)", "") or None
    if args.repeat_penalty is None:
        args.repeat_penalty = prompt("Repeat penalty (optional, press Enter to skip)", "") or None
    if not args.output:
        args.output = f"./models/{args.name}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def extract_filename(url):
    return os.path.basename(url).split("?")[0]

def detect_os():
    sysname = platform.system()
    if sysname == "Darwin":
        return "macos"
    elif sysname == "Linux":
        return "linux"
    elif sysname in ("Windows", "Microsoft"):
        return "windows"
    else:
        print(f"[error] Unsupported OS: {sysname}")
        sys.exit(1)

# ---------------------------------------------------------------------------
# Shell script templates
# ---------------------------------------------------------------------------
def shell_header():
    return textwrap.dedent('''\
        #!/usr/bin/env bash
        # ============================================================================
        # AUTO-GENERATED — llama.cpp model runner
        # Do not edit by hand. Re-run build_model_script.py to regenerate.
        # ============================================================================

        set -euo pipefail

        WORKDIR="$(cd "$(dirname "$0")" && pwd)"
        LLAMACPP_DIR="$WORKDIR/llama.cpp-bin"
        MODEL_BASE_DIR="$WORKDIR/models"
    ''')

def shell_config(llamacpp_tag, port):
    return textwrap.dedent(f'''\
        # ---------------------------------------------------------------------------
        # Configuration
        # ---------------------------------------------------------------------------
        LLAMACPP_TAG="{llamacpp_tag}"
        UNIFIED_PORT="{port}"

    ''')

def shell_helpers():
    return textwrap.dedent('''\
        # ---------------------------------------------------------------------------
        # Helpers
        # ---------------------------------------------------------------------------
        log()  { printf "\\033[1;34m[llama_server]\\033[0m %s\\n" "$*"; }
        warn() { printf "\\033[1;33m[warn] \\033[0m %s\\n" "$*"; }
        die()  { printf "\\033[1;31m[error]\\033[0m %s\\n" "$*" >&2; exit 1; }

        # TLS bypass
        CURL_EXTRA=()
        if [[ "${INSECURE_TLS:-1}" != "0" ]]; then
          CURL_EXTRA+=(-k)
        fi
        fetch() { curl -fSL "${CURL_EXTRA[@]}" "$@"; }

    ''')

def shell_platform_check_macos():
    return textwrap.dedent('''\
        # ---------------------------------------------------------------------------
        # Platform check
        # ---------------------------------------------------------------------------
        [[ "$(uname -s)" == "Darwin" ]] || die "This script targets macOS (Darwin)."
        [[ "$(uname -m)" == "arm64" ]] || die "Apple Silicon (arm64) required."

    ''')

def shell_install_macos():
    return textwrap.dedent('''\
        # ---------------------------------------------------------------------------
        # Download + install pre-built llama.cpp
        # ---------------------------------------------------------------------------
        install_llamacpp() {
          if [[ -x "$LLAMACPP_DIR/bin/llama-server" ]] || [[ -x "$LLAMACPP_DIR/llama-server" ]]; then
            log "llama-server already installed."
            return 0
          fi

          local tag="$LLAMACPP_TAG"
          log "Downloading llama.cpp pre-built release (tag: $tag)…"

          local archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-macos-arm64.tar.gz"
          local tmp_dir
          tmp_dir=$(mktemp -d)
          trap 'rm -rf "$tmp_dir"' EXIT

          fetch -o "$tmp_dir/llama.tar.gz" "$archive_url" \\
            || { die "Failed to download llama.cpp pre-built (macOS arm64)."; }

          mkdir -p "$LLAMACPP_DIR"
          tar -xzf "$tmp_dir/llama.tar.gz" -C "$tmp_dir"

          local server_path
          server_path=$(find "$tmp_dir" -type f -name "llama-server" | head -n1 || true)
          if [[ -z "$server_path" ]]; then
            die "Could not locate llama-server in the downloaded archive."
          fi
          local payload_dir
          payload_dir="$(dirname "$server_path")"
          if [[ "$(basename "$payload_dir")" == "bin" ]]; then
            payload_dir="$(dirname "$payload_dir")"
          fi
          cp -a "$payload_dir/." "$LLAMACPP_DIR/"

          xattr -dr com.apple.quarantine "$LLAMACPP_DIR" 2>/dev/null || true

          rm -rf "$tmp_dir"
          trap - EXIT

          if [[ ! -x "$LLAMACPP_DIR/bin/llama-server" ]] && [[ ! -x "$LLAMACPP_DIR/llama-server" ]]; then
            die "llama-server binary not found after extraction."
          fi

          log "llama-server installed (tag: $tag)."
        }

    ''')

def shell_platform_check_linux():
    return textwrap.dedent('''\
        # ---------------------------------------------------------------------------
        # Platform check
        # ---------------------------------------------------------------------------
        [[ "$(uname -s)" == "Linux" ]] || die "This script targets Linux."

        # ---------------------------------------------------------------------------
        # GPU detection
        # ---------------------------------------------------------------------------
        HAS_CUDA_GPU=false
        detect_cuda_gpu() {
          if command -v nvidia-smi >/dev/null 2>&1; then
            local driver_ver
            if driver_ver=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1); then
              HAS_CUDA_GPU=true
              log "NVIDIA GPU detected (driver ${driver_ver:-unknown})."
            else
              log "nvidia-smi present but no GPU responded — treating as CPU-only."
            fi
          fi
        }

    ''')

def shell_install_linux():
    return textwrap.dedent('''\
        # ---------------------------------------------------------------------------
        # Download + install pre-built llama.cpp
        # ---------------------------------------------------------------------------
        install_llamacpp() {
          if [[ -x "$LLAMACPP_DIR/bin/llama-server" ]] || [[ -x "$LLAMACPP_DIR/llama-server" ]]; then
            log "llama-server already installed."
            return 0
          fi

          local tag="$LLAMACPP_TAG"
          log "Downloading llama.cpp pre-built release (tag: $tag)…"

          local arch
          arch=$(uname -m)
          local archive_url=""
          local cudart_url=""

          if [[ "$HAS_CUDA_GPU" == true ]]; then
            local cuda_ver=""
            if command -v nvcc >/dev/null 2>&1; then
              cuda_ver=$(nvcc --version 2>&1 | grep -oP 'release \\\\K[0-9]+' | head -n1 || true)
            fi
            if [[ -z "$cuda_ver" ]]; then
              local d v
              for d in /usr/local/cuda-13* /usr/local/cuda-12*; do
                if [[ -d "$d" ]]; then
                  v=$(basename "$d" | grep -oP '\\\\d+' | head -n1 || true)
                  [[ -n "$v" ]] && cuda_ver="$v" && break
                fi
              done
            fi

            if [[ "$cuda_ver" == "13" ]]; then
              [[ "$arch" == "x86_64" ]] && archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-cuda-13.5-x64.tar.gz" && cudart_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/cudart-llama-${tag}-bin-ubuntu-cuda-13.5-x64.tar.gz"
              [[ "$arch" == "aarch64" ]] && archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-cuda-13.5-arm64.tar.gz" && cudart_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/cudart-llama-${tag}-bin-ubuntu-cuda-13.5-arm64.tar.gz"
            elif [[ "$arch" == "x86_64" ]]; then
              archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-cuda-12.4-x64.tar.gz"
              cudart_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/cudart-llama-${tag}-bin-ubuntu-cuda-12.4-x64.tar.gz"
            fi
          else
            [[ "$arch" == "x86_64" ]] && archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-linux-x64.tar.gz"
            [[ "$arch" == "aarch64" ]] && archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-linux-aarch64.tar.gz"
          fi

          if [[ -z "$archive_url" ]]; then
            die "Could not determine llama.cpp download URL for arch=$arch cuda=$HAS_CUDA_GPU."
          fi

          local tmp_dir
          tmp_dir=$(mktemp -d)
          trap 'rm -rf "$tmp_dir"' EXIT

          fetch -o "$tmp_dir/llama.tar.gz" "$archive_url" \\
            || { die "Failed to download llama.cpp pre-built."; }

          mkdir -p "$LLAMACPP_DIR"
          tar -xzf "$tmp_dir/llama.tar.gz" -C "$tmp_dir"

          local server_path
          server_path=$(find "$tmp_dir" -type f -name "llama-server" | head -n1 || true)
          if [[ -z "$server_path" ]]; then
            die "Could not locate llama-server in the downloaded archive."
          fi
          local payload_dir
          payload_dir="$(dirname "$server_path")"
          if [[ "$(basename "$payload_dir")" == "bin" ]]; then
            payload_dir="$(dirname "$payload_dir")"
          fi
          cp -a "$payload_dir/." "$LLAMACPP_DIR/"

          rm -rf "$tmp_dir"
          trap - EXIT

          if [[ ! -x "$LLAMACPP_DIR/bin/llama-server" ]] && [[ ! -x "$LLAMACPP_DIR/llama-server" ]]; then
            die "llama-server binary not found after extraction."
          fi

          # Install CUDA runtime if available
          if [[ -n "$cudart_url" ]]; then
            fetch -o "$tmp_dir/cudart.tar.gz" "$cudart_url" 2>/dev/null && {
              tar -xzf "$tmp_dir/cudart.tar.gz" -C "$tmp_dir"
              local cudart_dir
              cudart_dir=$(find "$tmp_dir" -type d -name "cudart-*" | head -n1 || true)
              if [[ -n "$cudart_dir" ]]; then
                cp "$cudart_dir"/*.dll "$LLAMACPP_DIR/" 2>/dev/null || true
                cp "$cudart_dir"/*.so "$LLAMACPP_DIR/" 2>/dev/null || true
              fi
              log "CUDA runtime libraries installed."
            } || log "CUDA cudart download failed — continuing without it."
          fi

          log "llama-server installed (tag: $tag)."
        }

    ''')

def _gen_shell_download_clean(model_name, display_name, model_dir_name, model_file_name,
                               mmproj_file_name, mmproj_url, mtp_file_name, mtp_url):
    lines = []
    lines.append("# ---------------------------------------------------------------------------")
    lines.append("# Download model")
    lines.append("# ---------------------------------------------------------------------------")
    lines.append("download_model() {")
    lines.append(f'  local MODEL_DIR="$MODEL_BASE_DIR/{model_dir_name}"')
    lines.append(f'  local MODEL_FILE="{model_file_name}"')
    if mmproj_file_name:
        lines.append(f'  local MMPROJ_FILE="{mmproj_file_name}"')
    if mtp_file_name:
        lines.append(f'  local MTP_FILE="{mtp_file_name}"')
    lines.append("")
    lines.append('  mkdir -p "$MODEL_DIR"')
    lines.append("")
    lines.append('  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then')
    lines.append(f'    log "Downloading {display_name} model…"')
    lines.append('    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "' + model_file_name.replace(model_file_name, 'PLACEHOLDER') + '"' if False else '')
    
    # OK this is still messy. Let me just build it line by line properly.
    lines = [
        "# ---------------------------------------------------------------------------",
        "# Download model",
        "# ---------------------------------------------------------------------------",
        "download_model() {",
        f'  local MODEL_DIR="$MODEL_BASE_DIR/{model_dir_name}"',
        f'  local MODEL_FILE="{model_file_name}"',
    ]
    if mmproj_file_name:
        lines.append(f'  local MMPROJ_FILE="{mmproj_file_name}"')
    if mtp_file_name:
        lines.append(f'  local MTP_FILE="{mtp_file_name}"')
    lines += [
        "",
        '  mkdir -p "$MODEL_DIR"',
        "",
        '  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then',
        f'    log "Downloading {display_name} model…"',
    ]
    lines.append('    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "' + 'GGUF_URL_PLACEHOLDER" \\')
    lines.append('      || { warn "Model download failed: $MODEL_FILE"; return 1; }')
    lines.append('  else')
    lines.append('    log "Model already present: $MODEL_FILE"')
    lines.append('  fi')
    
    if mmproj_url:
        lines += [
            "",
            "  # mmproj is optional",
            '  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then',
            f'    log "Downloading {display_name} mmproj…"',
            '    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "MMPROJ_URL_PLACEHOLDER" 2>/dev/null || {',
            '      log "  mmproj not available — running text-only."',
            "    }",
            "  else",
            '    log "mmproj already present: $MMPROJ_FILE"',
            "  fi",
        ]
    
    if mtp_url:
        lines += [
            "",
            "  # MTP draft optional",
            '  if [[ ! -s "$MODEL_DIR/$MTP_FILE" ]]; then',
            f'    log "Downloading {display_name} MTP draft…"',
            '    fetch -C - -o "$MODEL_DIR/$MTP_FILE" "MTP_URL_PLACEHOLDER" 2>/dev/null || {',
            '      log "  MTP draft not available — continuing without MTP."',
            "    }",
            "  else",
            '    log "MTP draft already present: $MTP_FILE"',
            "  fi",
        ]
    
    lines += ["}", ""]
    return "\n".join(lines)


def gen_shell_start(model_name, display_name, model_dir_name, model_file_name,
                    mmproj_file_name, mtp_file_name, context, temp, top_p, top_k,
                    cache_type_k, cache_type_v, batch_size, ubatch_size,
                    host, port, reasoning, reasoning_budget, enable_thinking,
                    flash_attention, min_p, repeat_penalty, os_type):
    """Generate the start_model() function for the shell script."""
    BS = "\\"  # single backslash for line continuation

    # Common args (without the initial exec line)
    common_args = [
        f"    --alias {model_name} {BS}",
        f"    --jinja {BS}",
        f"    --reasoning-budget {reasoning_budget} {BS}",
        f"    --reasoning {reasoning} {BS}",
        f"    --chat-template-kwargs '{{\"enable_thinking\":{enable_thinking}}}' {BS}",
        f"    --flash-attn {flash_attention} {BS}",
        f"    -c {context} {BS}",
        f"    -n -1 {BS}",
        f"    --cache-type-k {cache_type_k} {BS}",
        f"    --cache-type-v {cache_type_v} {BS}",
        f"    --batch-size {batch_size} {BS}",
        f"    --ubatch-size {ubatch_size} {BS}",
        f"    --temp {temp} {BS}",
        f"    --top-p {top_p} {BS}",
        f"    --top-k {top_k} {BS}",
        f"    --host {host} {BS}",
        f"    --port \"$UNIFIED_PORT\" {BS}",
        f"    --n-gpu-layers 999",
    ]
    if min_p:
        common_args.append(f"    --min-p {min_p}")
    if repeat_penalty:
        common_args.append(f"    --repeat-penalty {repeat_penalty}")

    # Build the full exec command for a given set of extra args
    def build_exec(extra_prefix="", extra_args=None, suffix_args=None):
        parts = [f'  exec llama-server {BS}']
        if extra_prefix:
            parts.append(f"    {extra_prefix} {BS}")
        if extra_args:
            parts.append(f"    {extra_args} {BS}")
        parts.extend(common_args)
        if suffix_args:
            parts.extend(suffix_args)
        return parts

    lines = []
    lines.append("# ---------------------------------------------------------------------------")
    lines.append("# Start server")
    lines.append("# ---------------------------------------------------------------------------")
    lines.append("start_model() {")
    lines.append(f'  local MODEL_DIR="$MODEL_BASE_DIR/{model_dir_name}"')
    lines.append(f'  local MODEL_FILE="{model_file_name}"')
    if mmproj_file_name:
        lines.append(f'  local MMPROJ_FILE="{mmproj_file_name}"')
    if mtp_file_name:
        lines.append(f'  local MTP_FILE="{mtp_file_name}"')
    lines += [
        "",
        '  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then',
        '    die "Model file missing: $MODEL_DIR/$MODEL_FILE"',
        "  fi",
        "",
        '  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"',
        "",
        f'  log "Starting llama-server ({display_name})…"',
        '  log "  Model: $MODEL_DIR/$MODEL_FILE"',
        '  log "  Port:  $UNIFIED_PORT"',
        f'  log "  Context: {context}"',
    ]
    if os_type == "macos":
        lines.append('  log "  Backend: Metal"')
    else:
        lines += [
            '  if [[ "$HAS_CUDA_GPU" == true ]]; then',
            '    log "  Backend: CUDA"',
            "  else",
            '    log "  Backend: CPU"',
            "  fi",
        ]

    # mmproj args
    if mmproj_file_name:
        lines += [
            "",
            "  local mmproj_args=()",
            '  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then',
            '    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")',
            '    log "  Vision: on ($MMPROJ_FILE)"',
            "  else",
            '    log "  Vision: off (no mmproj found)"',
            "  fi",
        ]

    # Build exec commands
    if mtp_file_name:
        # MTP path
        mtp_extra = f'--spec-type draft-mtp --spec-draft-model "$MODEL_DIR/$MTP_FILE"'
        if mmproj_file_name:
            exec_lines = build_exec(
                extra_prefix=f'-m "$MODEL_DIR/$MODEL_FILE"',
                extra_args='${mmproj_args[@]+"${mmproj_args[@]}"}',
                suffix_args=[f'    {mtp_extra}'],
            )
        else:
            exec_lines = build_exec(
                extra_prefix=f'-m "$MODEL_DIR/$MODEL_FILE" {mtp_extra}',
            )
        lines += [
            "",
            "  # MTP optional",
            '  if [[ -s "$MODEL_DIR/$MTP_FILE" ]]; then',
            '    log "  MTP: on (draft-mtp, $MTP_FILE)"',
        ]
        lines.extend(exec_lines)
        # Non-MTP path
        if mmproj_file_name:
            exec_lines2 = build_exec(
                extra_prefix=f'-m "$MODEL_DIR/$MODEL_FILE"',
                extra_args='${mmproj_args[@]+"${mmproj_args[@]}"}',
            )
        else:
            exec_lines2 = build_exec(
                extra_prefix=f'-m "$MODEL_DIR/$MODEL_FILE"',
            )
        lines += [
            "  else",
            '    log "  MTP: off (draft not found)"',
        ]
        lines.extend(exec_lines2)
        lines.append("  fi")
    else:
        # No MTP
        if mmproj_file_name:
            exec_lines = build_exec(
                extra_prefix=f'-m "$MODEL_DIR/$MODEL_FILE"',
                extra_args='${mmproj_args[@]+"${mmproj_args[@]}"}',
            )
        else:
            exec_lines = build_exec(
                extra_prefix=f'-m "$MODEL_DIR/$MODEL_FILE"',
            )
        lines.extend(exec_lines)

    lines += ["}", ""]
    return "\n".join(lines)

def gen_shell_main(os_type):
    lines = [
        "# ---------------------------------------------------------------------------",
        "# Main",
        "# ---------------------------------------------------------------------------",
        "main() {",
    ]
    if os_type == "linux":
        lines.append("  detect_cuda_gpu")
    lines += [
        "  install_llamacpp",
        '  download_model || die "Model download failed — aborting."',
        "  start_model",
        "}",
        "",
        'main "$@"',
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Windows batch template
# ---------------------------------------------------------------------------
def gen_windows_script(model_name, display_name, model_dir_name, model_file_name,
                       mmproj_file_name, mmproj_url, mtp_file_name, mtp_url,
                       context, temp, top_p, top_k, cache_type_k, cache_type_v,
                       batch_size, ubatch_size, host, port, reasoning,
                       reasoning_budget, enable_thinking, flash_attention,
                       min_p, repeat_penalty):
    parts = []

    # Header
    parts.append(f'''@echo off
setlocal enabledelayedexpansion
REM ===========================================================================
REM AUTO-GENERATED — llama.cpp model runner ({display_name})
REM Do not edit by hand. Re-run build_model_script.py to regenerate.
REM ===========================================================================

cd /d "%~dp0" || ( echo [error] Could not cd. ^& exit /b 1 )

REM ===========================================================================
REM GPU detection
REM ===========================================================================
set "HAS_CUDA=0"
where wmic >nul 2>&1
if errorlevel 1 goto :check_gpu_ps
for /f "tokens=*" %%G in ('wmic path win32_VideoController where "adapterram>0" get name 2^>nul ^| findstr /i /c:"NVIDIA" /c:"RTX" /c:"GTX"') do set "HAS_CUDA=1"
goto :check_gpu_done
:check_gpu_ps
for /f "usebackq delims=" %%G in (`powershell -NoProfile -Command "if ((Get-CimInstance Win32_VideoController).Name -match 'NVIDIA') {{ echo Y }}"` 2^>nul) do set "HAS_CUDA=1"
:check_gpu_done

where git >nul 2>&1 || ( echo [warn] git not found ^& exit /b 1 )
where curl >nul 2>&1 || ( echo [warn] curl not found ^& exit /b 1 )
where tar >nul 2>&1 || ( echo [warn] tar not found. Need 7-Zip or PowerShell. )

set "LLAMA_DIR=%~dp0llama.cpp-bin"
set "GPU="
if "%HAS_CUDA%"=="1" set "GPU=--n-gpu-layers 999"

''')

    # Install llama.cpp
    parts.append('''REM ===========================================================================
REM Install llama.cpp if missing
REM ===========================================================================
if exist "%LLAMA_DIR%\\llama-server.exe" goto :download_model

if "%HAS_CUDA%"=="1" (
  if exist "C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v13" (
    curl -fSL -k -o "%TEMP%\\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/llama-b12387-bin-win-cuda-13.5-x64.zip"
    curl -fSL -k -o "%TEMP%\\cudart.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/cudart-llama-bin-win-cuda-13.5-x64.zip"
  ) else (
    curl -fSL -k -o "%TEMP%\\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/llama-b12387-bin-win-cuda-12.4-x64.zip"
    curl -fSL -k -o "%TEMP%\\cudart.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/cudart-llama-bin-win-cuda-12.4-x64.zip"
  )
) else (
  curl -fSL -k -o "%TEMP%\\llama.zip" "https://github.com/ggml-org/llama.cpp/releases/download/b12387/llama-b12387-bin-win-cpu-x64.zip"
) || ( echo [error] Download failed. ^& exit /b 1 )

if not exist "%LLAMA_DIR%" mkdir "%LLAMA_DIR%"
tar -xf "%TEMP%\\llama.zip" -C "%TEMP%" 2>nul
if errorlevel 1 (
  for %%P in ("%ProgramFiles%\\PowerShell\\7\\pwsh.exe" "%ProgramFiles%\\PowerShell\\PowerShell\\7\\pwsh.exe" "%ProgramFiles%\\PowerShell\\6\\pwsh.exe") do (
    if exist "%%~P" ( "%%~P" -NoProfile -Command "Expand-Archive -LiteralPath '%%TEMP%%\\llama.zip' -DestinationPath '%%TEMP%%' -Force" && goto :llama_copied )
  )
  if exist "%ProgramFiles%\\7-Zip\\7z.exe" ( "%ProgramFiles%\\7-Zip\\7z.exe" x "%TEMP%\\llama.zip" -o"%TEMP%" -y >nul 2>&1 && goto :llama_copied )
  echo [error] Extract failed. ^& exit /b 1
)
:llama_copied
for /d %%D in ("%TEMP%\\llama-*") do ( if exist "%%D\\llama-server.exe" xcopy "%%D\\*" "%LLAMA_DIR%\\ " /E /I /Y >nul 2>&1 )
if not exist "%LLAMA_DIR%\\llama-server.exe" if exist "%TEMP%\\llama-server.exe" xcopy "%TEMP%\\*" "%LLAMA_DIR%\\ " /E /I /Y >nul 2>&1

if "%HAS_CUDA%"=="1" if exist "%TEMP%\\cudart.zip" (
  tar -xf "%TEMP%\\cudart.zip" -C "%TEMP%" 2>nul
  for /d %%D in ("%TEMP%\\cudart-*") do xcopy "%%D\\*.dll" "%LLAMA_DIR%\\ " /Y >nul 2>&1
  if exist "%TEMP%\\*.dll" xcopy "%TEMP%\\*.dll" "%LLAMA_DIR%\\ " /Y >nul 2>&1
  echo [llama_server] CUDA runtime libraries installed.
)
del /q "%TEMP%\\llama.zip" "%TEMP%\\cudart.zip" >nul 2>&1
if not exist "%LLAMA_DIR%\\llama-server.exe" ( echo [error] llama-server.exe not found. ^& exit /b 1 )
echo [llama_server] llama-server installed.

:download_model

''')

    # Download model
    model_dir_escaped = model_dir_name.replace("\\", "\\\\")
    model_file_escaped = model_file_name.replace("\\", "\\\\")
    parts.append(f'if not exist "%~dp0models\\\\{model_dir_escaped}" mkdir "%~dp0models\\\\{model_dir_escaped}"\n')
    parts.append(f'if not exist "%~dp0models\\\\{model_dir_escaped}\\\\{model_file_escaped}" (\n')
    parts.append(f'  echo [llama_server] Downloading {display_name} model...\n')
    parts.append(f'  curl -fSL -k -C - -o "%~dp0models\\\\{model_dir_escaped}\\\\{model_file_escaped}" "{mmproj_url.replace("mmproj_url", "GGUF_URL")}" || ( echo [error] Model download failed. ^& exit /b 1 )\n')
    parts.append(f') else ( echo [llama_server] {display_name} model already present. )\n')

    if mmproj_url:
        mmproj_escaped = mmproj_file_name.replace("\\", "\\\\")
        parts.append(f'if not exist "%~dp0models\\\\{model_dir_escaped}\\\\{mmproj_escaped}" (\n')
        parts.append(f'  curl -fSL -k -C - -o "%~dp0models\\\\{model_dir_escaped}\\\\{mmproj_escaped}" "{mmproj_url}" 2>nul || ( echo [llama_server] {display_name} mmproj not available — text-only. )\n')
        parts.append(f') else ( echo [llama_server] {display_name} mmproj already present. )\n')

    if mtp_url:
        mtp_escaped = mtp_file_name.replace("\\", "\\\\")
        parts.append(f'if not exist "%~dp0models\\\\{model_dir_escaped}\\\\{mtp_escaped}" (\n')
        parts.append(f'  curl -fSL -k -C - -o "%~dp0models\\\\{model_dir_escaped}\\\\{mtp_escaped}" "{mtp_url}" 2>nul || ( echo [llama_server] {display_name} MTP draft not available. )\n')
        parts.append(f') else ( echo [llama_server] {display_name} MTP draft already present. )\n')

    # Start
    parts.append('\n:run_model\n')
    parts.append(f'set "MODEL_DIR=%~dp0models\\{model_dir_escaped}"\n')
    parts.append('set "MM="\n')

    if mmproj_file_name:
        mmproj_escaped = mmproj_file_name.replace("\\", "\\\\")
        parts.append(f'if exist "%MODEL_DIR%\\{mmproj_escaped}" set "MM=--mmproj "%MODEL_DIR%\\{mmproj_escaped}""\n')

    if mtp_file_name:
        mtp_escaped = mtp_file_name.replace("\\", "\\\\")
        parts.append('set "MTP="\n')
        parts.append(f'if exist "%MODEL_DIR%\\{mtp_escaped}" set "MTP=--spec-type draft-mtp --spec-draft-model "%MODEL_DIR%\\{mtp_escaped}""\n')

    parts.append(f'echo [llama_server] Starting llama-server ({display_name})...\n')

    # Build llama-server command
    cmd = f'llama-server -m "%MODEL_DIR%\\{model_file_escaped}" '
    if mmproj_file_name:
        cmd += '!MM! '
    if mtp_file_name:
        cmd += '!MTP! '
    cmd += f'--alias {model_name} --jinja --reasoning-budget {reasoning_budget} --reasoning {reasoning} '
    cmd += f" --chat-template-kwargs '{{\"enable_thinking\":{enable_thinking}}}' "
    cmd += f'--flash-attn {flash_attention} -c {context} -n -1 --cache-type-k {cache_type_k} --cache-type-v {cache_type_v} --batch-size {batch_size} --ubatch-size {ubatch_size} --temp {temp} --top-p {top_p} --top-k {top_k} --host {host} --port {port} !GPU!'
    if min_p:
        cmd += f' --min-p {min_p}'
    if repeat_penalty:
        cmd += f' --repeat-penalty {repeat_penalty}'

    parts.append(cmd + '\n')
    parts.append('exit /b\n')

    return "".join(parts)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    args = parse_args()
    interactive(args)

    # Validate
    if not all([args.name, args.display, args.url]):
        print("[error] --name, --display, and --url are required.")
        sys.exit(1)

    model_name = args.name
    display_name = args.display
    model_dir_name = args.name  # default to name
    gguf_url = args.url
    mmproj_url = args.mmproj_url or ""
    mtp_url = args.mtp_url or ""
    mtp_file_name = args.mtp_file or (extract_filename(mtp_url) if mtp_url else "")
    model_file_name = extract_filename(gguf_url)
    mmproj_file_name = extract_filename(mmproj_url) if mmproj_url else ""
    output_dir = args.output

    os_type = detect_os()

    print(f"\n[build] OS: {os_type}")
    print(f"[build] Output dir: {output_dir}")

    # Generate
    if os_type in ("macos", "linux"):
        script_path = os.path.join(output_dir, f"run_{model_name}.sh")
        os.makedirs(output_dir, exist_ok=True)

        parts = []
        parts.append(shell_header())
        parts.append(shell_config(args.llamacpp, args.port))
        parts.append(shell_helpers())

        if os_type == "macos":
            parts.append(shell_platform_check_macos())
            parts.append(shell_install_macos())
        else:
            parts.append(shell_platform_check_linux())
            parts.append(shell_install_linux())

        # Replace placeholders in download
        dl = _gen_shell_download_clean(model_name, display_name, model_dir_name, model_file_name,
                                        mmproj_file_name, mmproj_url, mtp_file_name, mtp_url)
        dl = dl.replace("GGUF_URL_PLACEHOLDER", gguf_url)
        dl = dl.replace("MMPROJ_URL_PLACEHOLDER", mmproj_url)
        dl = dl.replace("MTP_URL_PLACEHOLDER", mtp_url)
        parts.append(dl)

        st = gen_shell_start(model_name, display_name, model_dir_name, model_file_name,
                             mmproj_file_name, mtp_file_name,
                             args.context, args.temp, args.top_p, args.top_k,
                             args.cache_k, args.cache_v, args.batch, args.ubatch,
                             args.host, args.port, args.reasoning, args.reasoning_budget,
                             args.enable_thinking, args.flash_attn,
                             args.min_p, args.repeat_penalty, os_type)
        parts.append(st)
        parts.append(gen_shell_main(os_type))

        with open(script_path, "w") as f:
            f.write("\n".join(parts) + "\n")
        os.chmod(script_path, 0o755)
        print(f"[llama_server] Generated: {script_path}")

    else:
        # Windows
        bat_path = os.path.join(output_dir, f"run_{model_name}.bat")
        os.makedirs(output_dir, exist_ok=True)

        content = gen_windows_script(
            model_name, display_name, model_dir_name, model_file_name,
            mmproj_file_name, mmproj_url, mtp_file_name, mtp_url,
            args.context, args.temp, args.top_p, args.top_k,
            args.cache_k, args.cache_v, args.batch, args.ubatch,
            args.host, args.port, args.reasoning, args.reasoning_budget,
            args.enable_thinking, args.flash_attn,
            args.min_p, args.repeat_penalty,
        )

        with open(bat_path, "w") as f:
            f.write(content)
        print(f"[llama_server] Generated: {bat_path}")

    # Summary
    print()
    print("=" * 56)
    print("  Model script generated successfully!")
    print("=" * 56)
    print()
    print(f"  Model:      {display_name}")
    print(f"  Key:        {model_name}")
    print(f"  Model file: {model_file_name}")
    print(f"  Context:    {args.context}")
    print(f"  Temp:       {args.temp} | Top-p: {args.top_p} | Top-k: {args.top_k}")
    print(f"  Cache:      k={args.cache_k} v={args.cache_v}")
    print(f"  Batch:      {args.batch} / {args.ubatch}")
    if mmproj_url:
        print(f"  Vision:     mmproj={mmproj_file_name}")
    if mtp_url:
        print(f"  MTP:        draft={mtp_file_name}")
    if args.min_p:
        print(f"  Min-p:      {args.min_p}")
    if args.repeat_penalty:
        print(f"  Repeat-penalty: {args.repeat_penalty}")
    print(f"  Output dir: {output_dir}")
    print()
    if os_type in ("macos", "linux"):
        print(f"  Run: cd {output_dir} && ./run_{model_name}.sh")
    else:
        print(f"  Run: cd {output_dir} && .\\run_{model_name}.bat")
    print()


if __name__ == "__main__":
    main()
