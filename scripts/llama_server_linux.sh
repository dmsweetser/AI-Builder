#!/usr/bin/env bash
# ============================================================================
# AI-Builder — llama.cpp Server (Linux — CUDA or CPU)
# ============================================================================
# Downloads pre-built llama.cpp release, downloads the requested model(s), and
# starts llama-server in the foreground.
#
# GPU: CUDA (NVIDIA) — auto-detected (CUDA 12 or 13)
# CPU: native x86_64 / aarch64 fallback
#
# Usage:
#   ./scripts/llama_server_linux.sh              # interactive menu
#   ./scripts/llama_server_linux.sh ministral    # start Ministral-3-14B
#   ./scripts/llama_server_linux.sh devstral     # start Devstral-Small-2-24B
#   ./scripts/llama_server_linux.sh gemma4       # start Gemma-4-26B-A4B-it
#   ./scripts/llama_server_linux.sh gemma4_small # start Gemma-4-E4B-it
#   ./scripts/llama_server_linux.sh gemma4_e2b   # start Gemma-4-E2B-it
#   ./scripts/llama_server_linux.sh qwen36       # start Qwen3.6-35B-A3B
#   ./scripts/llama_server_linux.sh lfm3vl       # start LFM3-VL-2B
#   ./scripts/llama_server_linux.sh all          # download all models (don't start)
# ============================================================================
set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WORKDIR="$(cd "$(dirname "$0")" && pwd)"
LLAMACPP_DIR="$WORKDIR/llama.cpp-bin"
MODEL_BASE_DIR="$WORKDIR/models"

# Pinned llama.cpp release (binaries live on the bNNNNN pre-releases, NOT on
# /releases/latest, which is a source-only "v1.0.0" release). Bump this to
# upgrade; asset names verified against b12387.
LLAMACPP_TAG="b12387"

# Unified port: all models use the same port so client configs need no
# per-model tweaking. The server is started/stopped by model key, but all
# traffic flows through a single port.
UNIFIED_PORT="${LLAMA_SERVER_PORT:-8080}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log()  { printf "\033[1;34m[llama_server]\033[0m %s\n" "$*"; }
warn() { printf "\033[1;33m[warn] \033[0m %s\n" "$*"; }
die()  { printf "\033[1;31m[error]\033[0m %s\n" "$*" >&2; exit 1; }

# TLS bypass: certificate verification is DISABLED by default.
# Set INSECURE_TLS=0 to re-enable certificate verification.
CURL_EXTRA=()
if [[ "${INSECURE_TLS:-1}" != "0" ]]; then
  log "INSECURE_TLS=1 — certificate verification is DISABLED."
  CURL_EXTRA+=(-k)
fi
fetch() { curl -fSL "${CURL_EXTRA[@]}" "$@"; }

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

detect_cuda_toolkit_version() {
  local cuda_ver=""
  if command -v nvcc >/dev/null 2>&1; then
    cuda_ver=$(nvcc --version 2>&1 | grep -oP 'release \K[0-9]+' | head -n1 || true)
  fi
  if [[ -z "$cuda_ver" ]]; then
    local d v
    for d in /usr/local/cuda-13* /usr/local/cuda-12*; do
      if [[ -d "$d" ]]; then
        v=$(basename "$d" | grep -oP '\d+' | head -n1 || true)
        if [[ -n "$v" ]]; then
          cuda_ver="$v"
          break
        fi
      fi
    done
  fi
  echo "$cuda_ver"
}

# ---------------------------------------------------------------------------
# Prerequisites
# ---------------------------------------------------------------------------
ensure_pkg() {
  local pkg="$1"
  local pm=""
  if command -v apt-get >/dev/null 2>&1; then pm="apt-get"
  elif command -v dnf >/dev/null 2>&1; then pm="dnf"
  elif command -v yum >/dev/null 2>&1; then pm="yum"
  elif command -v pacman >/dev/null 2>&1; then pm="pacman"
  fi

  case "$pm" in
    apt-get)
      if ! dpkg -s "$pkg" >/dev/null 2>&1; then
        log "Installing $pkg via apt…"
        sudo apt-get update -qq && sudo apt-get install -y -qq "$pkg" || warn "Failed to install $pkg via apt."
      fi
      ;;
    dnf)
      if ! rpm -q "$pkg" >/dev/null 2>&1; then
        log "Installing $pkg via dnf…"
        sudo dnf install -y "$pkg" || warn "Failed to install $pkg via dnf."
      fi
      ;;
    yum)
      if ! rpm -q "$pkg" >/dev/null 2>&1; then
        log "Installing $pkg via yum…"
        sudo yum install -y "$pkg" || warn "Failed to install $pkg via yum."
      fi
      ;;
    pacman)
      if ! pacman -Qi "$pkg" >/dev/null 2>&1; then
        log "Installing $pkg via pacman…"
        sudo pacman -Sy --noconfirm "$pkg" || warn "Failed to install $pkg via pacman."
      fi
      ;;
    *)
      warn "Unknown package manager — please install $pkg manually."
      ;;
  esac
}

install_prereqs() {
  log "Checking prerequisites…"
  command -v curl >/dev/null 2>&1 || ensure_pkg curl
  command -v tar  >/dev/null 2>&1 || ensure_pkg tar
  command -v curl >/dev/null 2>&1 || die "curl is required but not installed."
  command -v tar  >/dev/null 2>&1 || die "tar is required but not installed."
  log "Prerequisites ready."
}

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
    CUDA_LIB_VERSION="$(detect_cuda_toolkit_version)"

    if [[ "$CUDA_LIB_VERSION" == "13" ]]; then
      if [[ "$arch" == "x86_64" ]]; then
        archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-cuda-13.5-x64.tar.gz"
        cudart_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/cudart-llama-${tag}-bin-ubuntu-cuda-13.5-x64.tar.gz"
      elif [[ "$arch" == "aarch64" ]]; then
        archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-cuda-13.5-arm64.tar.gz"
        cudart_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/cudart-llama-${tag}-bin-ubuntu-cuda-13.5-arm64.tar.gz"
      fi
    elif [[ "$arch" == "x86_64" ]]; then
      archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-cuda-12.8-x64.tar.gz"
      cudart_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/cudart-llama-${tag}-bin-ubuntu-cuda-12.8-x64.tar.gz"
    fi

    if [[ -z "$archive_url" ]]; then
      warn "No CUDA pre-built found for arch=$arch CUDA=${CUDA_LIB_VERSION:-unknown}. Falling back to CPU."
      HAS_CUDA_GPU=false
    else
      log "CUDA pre-built selected (CUDA ${CUDA_LIB_VERSION:-unknown}, $arch)."
    fi
  fi

  if [[ "$HAS_CUDA_GPU" == false ]] && [[ -z "$archive_url" ]]; then
    if [[ "$arch" == "x86_64" ]]; then
      archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-x64.tar.gz"
    elif [[ "$arch" == "aarch64" ]]; then
      archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-ubuntu-arm64.tar.gz"
    else
      die "Unsupported architecture: $arch"
    fi
    log "CPU pre-built selected for $arch."
  fi

  local tmp_dir
  tmp_dir=$(mktemp -d)
  trap 'rm -rf "$tmp_dir"' RETURN

  fetch -o "$tmp_dir/llama.tar.gz" "$archive_url" \
    || { die "Failed to download llama.cpp pre-built."; }

  mkdir -p "$LLAMACPP_DIR"
  tar -xzf "$tmp_dir/llama.tar.gz" -C "$tmp_dir"

  local extracted_dir
  extracted_dir=$(find "$tmp_dir" -maxdepth 1 -type d -name "llama-*" | head -n1 || true)
  if [[ -n "$extracted_dir" && -e "$extracted_dir/bin/llama-server" ]]; then
    cp -a "$extracted_dir/." "$LLAMACPP_DIR/"
  elif [[ -e "$tmp_dir/bin/llama-server" ]]; then
    cp -a "$tmp_dir/." "$LLAMACPP_DIR/"
  else
    die "Could not locate llama-server in the downloaded archive."
  fi

  if [[ -n "$cudart_url" ]]; then
    log "Downloading CUDA runtime libraries…"
    if fetch -o "$tmp_dir/cudart.tar.gz" "$cudart_url"; then
      tar -xzf "$tmp_dir/cudart.tar.gz" -C "$tmp_dir"
      local cudart_dir
      cudart_dir=$(find "$tmp_dir" -maxdepth 1 -type d -name "cudart-*" | head -n1 || true)
      mkdir -p "$LLAMACPP_DIR/lib"
      if [[ -n "$cudart_dir" ]]; then
        cp -a "$cudart_dir"/. "$LLAMACPP_DIR/lib/" 2>/dev/null || true
      elif compgen -G "$tmp_dir/*.so*" >/dev/null; then
        cp -a "$tmp_dir"/*.so* "$LLAMACPP_DIR/lib/" 2>/dev/null || true
      fi
      log "CUDA runtime libraries installed."
    else
      warn "Failed to download CUDA runtime libraries (non-fatal) — server may fail to start."
    fi
  fi

  rm -rf "$tmp_dir"
  trap - RETURN

  if [[ ! -x "$LLAMACPP_DIR/bin/llama-server" ]] && [[ ! -x "$LLAMACPP_DIR/llama-server" ]]; then
    die "llama-server binary not found after extraction."
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "llama-server installed (tag: $tag, backend: $backend_label)."
}

# ---------------------------------------------------------------------------
# Download + start: ministral
# ---------------------------------------------------------------------------
download_ministral() {
  local MODEL_DIR="$MODEL_BASE_DIR/Ministral-3-14B-Instruct-2512-Q4_K_M"
  local MODEL_FILE="Ministral-3-14B-Instruct-2512-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F16.gguf"
  local MODEL_URL="https://huggingface.co/unsloth/Ministral-3-14B-Instruct-2512-GGUF/resolve/main/Ministral-3-14B-Instruct-2512-Q4_K_M.gguf?download=true"
  local MMPROJ_URL="https://huggingface.co/unsloth/Ministral-3-14B-Instruct-2512-GGUF/resolve/main/mmproj-F16.gguf?download=true"

  mkdir -p "$MODEL_DIR"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    log "Downloading Ministral-3-14B model…"
    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "$MODEL_URL" \
      || { warn "Model download failed: $MODEL_FILE"; return 1; }
  else
    log "Model already present: $MODEL_FILE"
  fi

  # mmproj is optional
  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    log "Downloading Ministral-3-14B mmproj…"
    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "$MMPROJ_URL" 2>/dev/null || {
      log "  mmproj not available — running text-only."
    }
  else
    log "mmproj already present: $MMPROJ_FILE"
  fi
}

start_ministral() {
  local MODEL_DIR="$MODEL_BASE_DIR/Ministral-3-14B-Instruct-2512-Q4_K_M"
  local MODEL_FILE="Ministral-3-14B-Instruct-2512-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F16.gguf"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    die "Model file missing: $MODEL_DIR/$MODEL_FILE"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"
  if [[ -d "$LLAMACPP_DIR/lib" ]]; then
    export LD_LIBRARY_PATH="$LLAMACPP_DIR/lib:${LD_LIBRARY_PATH:-}"
  fi

  log "Starting llama-server (Ministral-3-14B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  if [[ "$HAS_CUDA_GPU" == true ]]; then
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias ministral \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 262144 \
      -n -1 \
      --cache-type-k q8_0 \
      --cache-type-v q8_0 \
      --batch-size 512 \
      --ubatch-size 512 \
      --temp 0.7 \
      --top-p 0.8 \
      --top-k 30 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT" \
      --n-gpu-layers 999
  else
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias ministral \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 262144 \
      -n -1 \
      --cache-type-k q8_0 \
      --cache-type-v q8_0 \
      --batch-size 512 \
      --ubatch-size 512 \
      --temp 0.7 \
      --top-p 0.8 \
      --top-k 30 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT"
  fi
}

# ---------------------------------------------------------------------------
# Download + start: devstral
# ---------------------------------------------------------------------------
download_devstral() {
  local MODEL_DIR="$MODEL_BASE_DIR/Devstral-Small-2-24B-Instruct-2512-Q4_K_M"
  local MODEL_FILE="Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F32.gguf"
  local MODEL_URL="https://huggingface.co/unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF/resolve/main/Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf?download=true"
  local MMPROJ_URL="https://huggingface.co/unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF/resolve/main/mmproj-F32.gguf?download=true"

  mkdir -p "$MODEL_DIR"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    log "Downloading Devstral-Small-2-24B model…"
    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "$MODEL_URL" \
      || { warn "Model download failed: $MODEL_FILE"; return 1; }
  else
    log "Model already present: $MODEL_FILE"
  fi

  # mmproj is optional
  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    log "Downloading Devstral-Small-2-24B mmproj…"
    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "$MMPROJ_URL" 2>/dev/null || {
      log "  mmproj not available — running text-only."
    }
  else
    log "mmproj already present: $MMPROJ_FILE"
  fi
}

start_devstral() {
  local MODEL_DIR="$MODEL_BASE_DIR/Devstral-Small-2-24B-Instruct-2512-Q4_K_M"
  local MODEL_FILE="Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F32.gguf"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    die "Model file missing: $MODEL_DIR/$MODEL_FILE"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"
  if [[ -d "$LLAMACPP_DIR/lib" ]]; then
    export LD_LIBRARY_PATH="$LLAMACPP_DIR/lib:${LD_LIBRARY_PATH:-}"
  fi

  log "Starting llama-server (Devstral-Small-2-24B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  if [[ "$HAS_CUDA_GPU" == true ]]; then
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias devstral \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 262144 \
      -n -1 \
      --cache-type-k q8_0 \
      --cache-type-v q8_0 \
      --batch-size 1024 \
      --ubatch-size 1024 \
      --temp 0.7 \
      --top-p 0.85 \
      --top-k 40 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT" \
      --n-gpu-layers 999
  else
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias devstral \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 262144 \
      -n -1 \
      --cache-type-k q8_0 \
      --cache-type-v q8_0 \
      --batch-size 1024 \
      --ubatch-size 1024 \
      --temp 0.7 \
      --top-p 0.85 \
      --top-k 40 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT"
  fi
}

# ---------------------------------------------------------------------------
# Download + start: gemma4
# ---------------------------------------------------------------------------
download_gemma4() {
  local MODEL_DIR="$MODEL_BASE_DIR/gemma-4-26B-A4B-it-UD-Q4_K_M"
  local MODEL_FILE="gemma-4-26B-A4B-it-UD-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F32.gguf"
  local MTP_FILE="mtp-gemma-4-26B-A4B-it.gguf"
  local MODEL_URL="https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/gemma-4-26B-A4B-it-UD-Q4_K_M.gguf?download=true"
  local MMPROJ_URL="https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/mmproj-F32.gguf?download=true"
  local MTP_URL="https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/mtp-gemma-4-26B-A4B-it.gguf?download=true"

  mkdir -p "$MODEL_DIR"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    log "Downloading Gemma-4-26B-A4B model…"
    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "$MODEL_URL" \
      || { warn "Model download failed: $MODEL_FILE"; return 1; }
  else
    log "Model already present: $MODEL_FILE"
  fi

  # mmproj is optional
  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    log "Downloading Gemma-4-26B-A4B mmproj…"
    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "$MMPROJ_URL" 2>/dev/null || {
      log "  mmproj not available — running text-only."
    }
  else
    log "mmproj already present: $MMPROJ_FILE"
  fi

  # MTP draft optional
  if [[ ! -s "$MODEL_DIR/$MTP_FILE" ]]; then
    log "Downloading Gemma-4-26B-A4B MTP draft…"
    fetch -C - -o "$MODEL_DIR/$MTP_FILE" "$MTP_URL" 2>/dev/null || {
      log "  MTP draft not available — continuing without MTP."
    }
  else
    log "MTP draft already present: $MTP_FILE"
  fi
}

start_gemma4() {
  local MODEL_DIR="$MODEL_BASE_DIR/gemma-4-26B-A4B-it-UD-Q4_K_M"
  local MODEL_FILE="gemma-4-26B-A4B-it-UD-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F32.gguf"
  local MTP_FILE="mtp-gemma-4-26B-A4B-it.gguf"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    die "Model file missing: $MODEL_DIR/$MODEL_FILE"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"
  if [[ -d "$LLAMACPP_DIR/lib" ]]; then
    export LD_LIBRARY_PATH="$LLAMACPP_DIR/lib:${LD_LIBRARY_PATH:-}"
  fi

  log "Starting llama-server (Gemma-4-26B-A4B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  # Gemma-4-26B-A4B: MTP optional
  if [[ -s "$MODEL_DIR/$MTP_FILE" ]]; then
    log "  MTP: on (draft-mtp, mtp-gemma-4-26B-A4B-it.gguf)"
    if [[ "$HAS_CUDA_GPU" == true ]]; then
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --spec-type draft-mtp --spec-draft-model "$MODEL_DIR/$MTP_FILE" \
        --alias gemma4 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 1024 \
        --ubatch-size 1024 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT" \
        --n-gpu-layers 999
    else
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --spec-type draft-mtp --spec-draft-model "$MODEL_DIR/$MTP_FILE" \
        --alias gemma4 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 1024 \
        --ubatch-size 1024 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT"
    fi
  else
    log "  MTP: off (draft not found)"
    if [[ "$HAS_CUDA_GPU" == true ]]; then
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --alias gemma4 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 1024 \
        --ubatch-size 1024 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT" \
        --n-gpu-layers 999
    else
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --alias gemma4 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 1024 \
        --ubatch-size 1024 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT"
    fi
  fi
}

# ---------------------------------------------------------------------------
# Download + start: gemma4_small
# ---------------------------------------------------------------------------
download_gemma4_small() {
  local MODEL_DIR="$MODEL_BASE_DIR/gemma-4-E4B-it-Q4_K_M"
  local MODEL_FILE="gemma-4-E4B-it-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F16.gguf"
  local MODEL_URL="https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/resolve/main/gemma-4-E4B-it-Q4_K_M.gguf?download=true"
  local MMPROJ_URL="https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/resolve/main/mmproj-F16.gguf?download=true"

  mkdir -p "$MODEL_DIR"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    log "Downloading Gemma-4-E4B-it model…"
    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "$MODEL_URL" \
      || { warn "Model download failed: $MODEL_FILE"; return 1; }
  else
    log "Model already present: $MODEL_FILE"
  fi

  # mmproj is optional
  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    log "Downloading Gemma-4-E4B-it mmproj…"
    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "$MMPROJ_URL" 2>/dev/null || {
      log "  mmproj not available — running text-only."
    }
  else
    log "mmproj already present: $MMPROJ_FILE"
  fi
}

start_gemma4_small() {
  local MODEL_DIR="$MODEL_BASE_DIR/gemma-4-E4B-it-Q4_K_M"
  local MODEL_FILE="gemma-4-E4B-it-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F16.gguf"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    die "Model file missing: $MODEL_DIR/$MODEL_FILE"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"
  if [[ -d "$LLAMACPP_DIR/lib" ]]; then
    export LD_LIBRARY_PATH="$LLAMACPP_DIR/lib:${LD_LIBRARY_PATH:-}"
  fi

  log "Starting llama-server (Gemma-4-E4B-it)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 131072"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  if [[ "$HAS_CUDA_GPU" == true ]]; then
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias gemma4_small \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 131072 \
      -n -1 \
      --cache-type-k q4_0 \
      --cache-type-v q4_0 \
      --batch-size 256 \
      --ubatch-size 256 \
      --temp 0.7 \
      --top-p 0.8 \
      --top-k 25 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT" \
      --n-gpu-layers 999
  else
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias gemma4_small \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 131072 \
      -n -1 \
      --cache-type-k q4_0 \
      --cache-type-v q4_0 \
      --batch-size 256 \
      --ubatch-size 256 \
      --temp 0.7 \
      --top-p 0.8 \
      --top-k 25 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT"
  fi
}

# ---------------------------------------------------------------------------
# Download + start: gemma4_e2b
# ---------------------------------------------------------------------------
download_gemma4_e2b() {
  local MODEL_DIR="$MODEL_BASE_DIR/gemma-4-E2B-it-Q4_K_M"
  local MODEL_FILE="gemma-4-E2B-it-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F16.gguf"
  local MODEL_URL="https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/gemma-4-E2B-it-Q4_K_M.gguf?download=true"
  local MMPROJ_URL="https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/mmproj-F16.gguf?download=true"

  mkdir -p "$MODEL_DIR"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    log "Downloading Gemma-4-E2B-it model…"
    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "$MODEL_URL" \
      || { warn "Model download failed: $MODEL_FILE"; return 1; }
  else
    log "Model already present: $MODEL_FILE"
  fi

  # mmproj is optional
  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    log "Downloading Gemma-4-E2B-it mmproj…"
    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "$MMPROJ_URL" 2>/dev/null || {
      log "  mmproj not available — running text-only."
    }
  else
    log "mmproj already present: $MMPROJ_FILE"
  fi
}

start_gemma4_e2b() {
  local MODEL_DIR="$MODEL_BASE_DIR/gemma-4-E2B-it-Q4_K_M"
  local MODEL_FILE="gemma-4-E2B-it-Q4_K_M.gguf"
  local MMPROJ_FILE="mmproj-F16.gguf"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    die "Model file missing: $MODEL_DIR/$MODEL_FILE"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"
  if [[ -d "$LLAMACPP_DIR/lib" ]]; then
    export LD_LIBRARY_PATH="$LLAMACPP_DIR/lib:${LD_LIBRARY_PATH:-}"
  fi

  log "Starting llama-server (Gemma-4-E2B-it)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 131072"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  if [[ "$HAS_CUDA_GPU" == true ]]; then
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias gemma4_e2b \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 131072 \
      -n -1 \
      --cache-type-k q4_0 \
      --cache-type-v q4_0 \
      --batch-size 256 \
      --ubatch-size 256 \
      --temp 1.0 \
      --top-p 0.95 \
      --top-k 64 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT" \
      --n-gpu-layers 999
  else
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias gemma4_e2b \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --chat-template-kwargs '{"enable_thinking":false}' \
      --flash-attn on \
      -c 131072 \
      -n -1 \
      --cache-type-k q4_0 \
      --cache-type-v q4_0 \
      --batch-size 256 \
      --ubatch-size 256 \
      --temp 1.0 \
      --top-p 0.95 \
      --top-k 64 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT"
  fi
}

# ---------------------------------------------------------------------------
# Download + start: qwen36
# ---------------------------------------------------------------------------
download_qwen36() {
  local MODEL_DIR="$MODEL_BASE_DIR/Qwen3.6-35B-A3B-UD-IQ4_XS"
  local MODEL_FILE="Qwen3.6-35B-A3B-UD-IQ4_XS.gguf"
  local MMPROJ_FILE="mmproj-F32.gguf"
  local MTP_FILE="Qwen3.6-35B-A3B-MTP-draft.gguf"
  local MODEL_URL="https://huggingface.co/unsloth/Qwen3.6-35B-A3B-MTP-GGUF/resolve/main/Qwen3.6-35B-A3B-UD-IQ4_XS.gguf?download=true"
  local MMPROJ_URL="https://huggingface.co/unsloth/Qwen3.6-35B-A3B-MTP-GGUF/resolve/main/mmproj-F32.gguf?download=true"
  local MTP_URL="https://huggingface.co/unsloth/Qwen3.6-35B-A3B-MTP-GGUF/resolve/main/Qwen3.6-35B-A3B-MTP-draft.gguf?download=true"

  mkdir -p "$MODEL_DIR"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    log "Downloading Qwen3.6-35B-A3B model…"
    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "$MODEL_URL" \
      || { warn "Model download failed: $MODEL_FILE"; return 1; }
  else
    log "Model already present: $MODEL_FILE"
  fi

  # mmproj is optional
  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    log "Downloading Qwen3.6-35B-A3B mmproj…"
    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "$MMPROJ_URL" 2>/dev/null || {
      log "  mmproj not available — running text-only."
    }
  else
    log "mmproj already present: $MMPROJ_FILE"
  fi

  # MTP draft optional
  if [[ ! -s "$MODEL_DIR/$MTP_FILE" ]]; then
    log "Downloading Qwen3.6-35B-A3B MTP draft…"
    fetch -C - -o "$MODEL_DIR/$MTP_FILE" "$MTP_URL" 2>/dev/null || {
      log "  MTP draft not available — continuing without MTP."
    }
  else
    log "MTP draft already present: $MTP_FILE"
  fi
}

start_qwen36() {
  local MODEL_DIR="$MODEL_BASE_DIR/Qwen3.6-35B-A3B-UD-IQ4_XS"
  local MODEL_FILE="Qwen3.6-35B-A3B-UD-IQ4_XS.gguf"
  local MMPROJ_FILE="mmproj-F32.gguf"
  local MTP_FILE="Qwen3.6-35B-A3B-MTP-draft.gguf"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    die "Model file missing: $MODEL_DIR/$MODEL_FILE"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"
  if [[ -d "$LLAMACPP_DIR/lib" ]]; then
    export LD_LIBRARY_PATH="$LLAMACPP_DIR/lib:${LD_LIBRARY_PATH:-}"
  fi

  log "Starting llama-server (Qwen3.6-35B-A3B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  # Qwen3.6-35B-A3B: MTP optional
  if [[ -s "$MODEL_DIR/$MTP_FILE" ]]; then
    log "  MTP: on (draft-mtp, Qwen3.6-35B-A3B-MTP-draft.gguf)"
    if [[ "$HAS_CUDA_GPU" == true ]]; then
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --spec-type draft-mtp --spec-draft-model "$MODEL_DIR/$MTP_FILE" \
        --alias qwen36 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 512 \
        --ubatch-size 512 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT" \
        --n-gpu-layers 999
    else
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --spec-type draft-mtp --spec-draft-model "$MODEL_DIR/$MTP_FILE" \
        --alias qwen36 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 512 \
        --ubatch-size 512 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT"
    fi
  else
    log "  MTP: off (draft not found)"
    if [[ "$HAS_CUDA_GPU" == true ]]; then
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --alias qwen36 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 512 \
        --ubatch-size 512 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT" \
        --n-gpu-layers 999
    else
      exec llama-server \
        -m "$MODEL_DIR/$MODEL_FILE" \
        ${mmproj_args[@]+"${mmproj_args[@]}"} \
        --alias qwen36 \
        --jinja \
        --reasoning-budget 0 \
        --reasoning off \
        --chat-template-kwargs '{"enable_thinking":false}' \
        --flash-attn on \
        -c 262144 \
        -n -1 \
        --cache-type-k q8_0 \
        --cache-type-v q8_0 \
        --batch-size 512 \
        --ubatch-size 512 \
        --temp 0.7 \
        --top-p 0.9 \
        --top-k 50 \
        --host 0.0.0.0 \
        --port "$UNIFIED_PORT"
    fi
  fi
}

# ---------------------------------------------------------------------------
# Download + start: lfm3vl
# ---------------------------------------------------------------------------
download_lfm3vl() {
  local MODEL_DIR="$MODEL_BASE_DIR/LFM3-VL-2B"
  local MODEL_FILE="LFM3-VL-2B-BF16.gguf"
  local MMPROJ_FILE="mmproj-LFM3-VL-2B-BF16.gguf"
  local MODEL_URL="https://huggingface.co/LiquidAI/LFM3-VL-2B-GGUF/resolve/main/LFM3-VL-2B-BF16.gguf?download=true"
  local MMPROJ_URL="https://huggingface.co/LiquidAI/LFM3-VL-2B-GGUF/resolve/main/mmproj-LFM3-VL-2B-BF16.gguf?download=true"

  mkdir -p "$MODEL_DIR"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    log "Downloading LFM3-VL-2B model…"
    fetch -C - -o "$MODEL_DIR/$MODEL_FILE" "$MODEL_URL" \
      || { warn "Model download failed: $MODEL_FILE"; return 1; }
  else
    log "Model already present: $MODEL_FILE"
  fi

  # mmproj is optional
  if [[ ! -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    log "Downloading LFM3-VL-2B mmproj…"
    fetch -C - -o "$MODEL_DIR/$MMPROJ_FILE" "$MMPROJ_URL" 2>/dev/null || {
      log "  mmproj not available — running text-only."
    }
  else
    log "mmproj already present: $MMPROJ_FILE"
  fi
}

start_lfm3vl() {
  local MODEL_DIR="$MODEL_BASE_DIR/LFM3-VL-2B"
  local MODEL_FILE="LFM3-VL-2B-BF16.gguf"
  local MMPROJ_FILE="mmproj-LFM3-VL-2B-BF16.gguf"

  if [[ ! -s "$MODEL_DIR/$MODEL_FILE" ]]; then
    die "Model file missing: $MODEL_DIR/$MODEL_FILE"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"
  if [[ -d "$LLAMACPP_DIR/lib" ]]; then
    export LD_LIBRARY_PATH="$LLAMACPP_DIR/lib:${LD_LIBRARY_PATH:-}"
  fi

  log "Starting llama-server (LFM3-VL-2B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 131072"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  if [[ "$HAS_CUDA_GPU" == true ]]; then
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias lfm3vl \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --flash-attn on \
      -c 131072 \
      -n -1 \
      --cache-type-k f16 \
      --cache-type-v f16 \
      --batch-size 512 \
      --ubatch-size 512 \
      --temp 0.1 \
      --top-p 1.0 \
      --top-k 50 \
      --min-p 0.0 \
      --repeat-penalty 1.1 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT" \
      --n-gpu-layers 999
  else
    exec llama-server \
      -m "$MODEL_DIR/$MODEL_FILE" \
      ${mmproj_args[@]+"${mmproj_args[@]}"} \
      --alias lfm3vl \
      --jinja \
      --reasoning-budget 0 \
      --reasoning off \
      --flash-attn on \
      -c 131072 \
      -n -1 \
      --cache-type-k f16 \
      --cache-type-v f16 \
      --batch-size 512 \
      --ubatch-size 512 \
      --temp 0.1 \
      --top-p 1.0 \
      --top-k 50 \
      --min-p 0.0 \
      --repeat-penalty 1.1 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT"
  fi
}

# ---------------------------------------------------------------------------
# Download ALL models (no start)
# ---------------------------------------------------------------------------
download_all() {
  install_llamacpp
  local failed=0

  download_ministral    || failed=$((failed + 1))
  download_devstral     || failed=$((failed + 1))
  download_gemma4       || failed=$((failed + 1))
  download_gemma4_small || failed=$((failed + 1))
  download_gemma4_e2b   || failed=$((failed + 1))
  download_qwen36       || failed=$((failed + 1))
  download_lfm3vl       || failed=$((failed + 1))

  if [[ "$failed" -gt 0 ]]; then
    warn "$failed model download(s) failed."
  fi
  log "All models downloaded. Use $0 <model> to start a server."
  [[ "$failed" -eq 0 ]] || exit 1
}

# ---------------------------------------------------------------------------
# Interactive menu
# ---------------------------------------------------------------------------
show_menu() {
  echo "" >&2
  echo "============================================" >&2
  echo "  AI-Builder — llama.cpp Server (Linux)" >&2
  echo "============================================" >&2
  echo "" >&2
  echo "  1) Ministral-3-14B       (256K ctx, Q4_K_M)" >&2
  echo "  2) Devstral-Small-2-24B  (256K ctx, Q4_K_M)" >&2
  echo "  3) Gemma-4-26B-A4B-it    (256K ctx, Q4_K_M, MTP)" >&2
  echo "  4) Gemma-4-E4B-it       (128K ctx, Q4_K_M)" >&2
  echo "  5) Gemma-4-E2B-it       (128K ctx, Q4_K_M)" >&2
  echo "  6) Qwen3.6-35B-A3B      (256K ctx, IQ4_XS, MTP)" >&2
  echo "  7) LFM3-VL-2B           (128K ctx, BF16, vision)" >&2
  echo "  8) Download ALL models" >&2
  echo "  0) Exit" >&2
  echo "" >&2
  echo "  Or run: $0 <ministral|devstral|gemma4|gemma4_small|gemma4_e2b|qwen36|lfm3vl|all>" >&2
  echo "" >&2

  local choice
  while true; do
    read -rp "Select model [1-8, 0=exit]: " choice
    case "$choice" in
      1) echo "ministral"; return 0 ;;
      2) echo "devstral"; return 0 ;;
      3) echo "gemma4"; return 0 ;;
      4) echo "gemma4_small"; return 0 ;;
      5) echo "gemma4_e2b"; return 0 ;;
      6) echo "qwen36"; return 0 ;;
      7) echo "lfm3vl"; return 0 ;;
      8) echo "all"; return 0 ;;
      0) echo "exit"; return 0 ;;
      *) warn "Invalid choice." ;;
    esac
  done
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
main() {
  local selected="${1:-}"

  detect_cuda_gpu

  if [[ -z "$selected" ]]; then
    selected="$(show_menu)"
  fi

  case "$selected" in
    ministral)
      install_prereqs
      install_llamacpp
      download_ministral || die "Model download failed — aborting."
      start_ministral
      ;;
    devstral)
      install_prereqs
      install_llamacpp
      download_devstral || die "Model download failed — aborting."
      start_devstral
      ;;
    gemma4)
      install_prereqs
      install_llamacpp
      download_gemma4 || die "Model download failed — aborting."
      start_gemma4
      ;;
    gemma4_small)
      install_prereqs
      install_llamacpp
      download_gemma4_small || die "Model download failed — aborting."
      start_gemma4_small
      ;;
    gemma4_e2b)
      install_prereqs
      install_llamacpp
      download_gemma4_e2b || die "Model download failed — aborting."
      start_gemma4_e2b
      ;;
    qwen36)
      install_prereqs
      install_llamacpp
      download_qwen36 || die "Model download failed — aborting."
      start_qwen36
      ;;
    lfm3vl)
      install_prereqs
      install_llamacpp
      download_lfm3vl || die "Model download failed — aborting."
      start_lfm3vl
      ;;
    all)
      install_prereqs
      download_all
      ;;
    exit)
      log "Goodbye."
      exit 0
      ;;
    *)
      warn "Unknown model: $selected"
      log "Valid choices: ministral devstral gemma4 gemma4_small gemma4_e2b qwen36 lfm3vl all"
      exit 1
      ;;
  esac
}

main "$@"
