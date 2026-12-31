#!/usr/bin/env bash
# ============================================================================
# AI-Builder — Model Script Builder (Linux — CUDA or CPU)
# Interactive: prompts for model URL, name, context size, etc.
# Downloads llama.cpp, downloads the model, generates a reusable runner script.
#
# Usage:
#   ./build_model_script_linux.sh                          # interactive prompts
#   ./build_model_script_linux.sh --name <key> --url <url> # non-interactive
#
# After the interview, generates scripts/run_<model_name>.sh which can be
# re-run anytime to start the server without re-running the interview.
# ============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WORKDIR="$(cd "$(dirname "$0")" && pwd)"
LLAMACPP_DIR="$WORKDIR/llama.cpp-bin"
MODEL_BASE_DIR="$WORKDIR/models"

LLAMACPP_TAG="${LLAMACPP_TAG:-b13802}"
UNIFIED_PORT="${LLAMA_SERVER_PORT:-8080}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log()  { printf "\033[1;34m[llama_server]\033[0m %s\n" "$*"; }
warn() { printf "\033[1;33m[warn] \033[0m %s\n" "$*"; }
die()  { printf "\033[1;31m[error]\033[0m %s\n" "$*" >&2; exit 1; }
diag() { printf "\033[1;36m[diag]\033[0m %s\n" "$*" >&2; }

CURL_EXTRA=()
if [[ "${INSECURE_TLS:-1}" != "0" ]]; then
  log "INSECURE_TLS=1 — certificate verification is DISABLED."
  CURL_EXTRA+=(-k)
fi
fetch() { curl -fSL "${CURL_EXTRA[@]}" "$@"; }

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
LEGACY_NAME=""
LEGACY_DISPLAY=""
LEGACY_URL=""
LEGACY_MMPROJ_URL=""
LEGACY_MTP_URL=""
LEGACY_MTP_FILE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name)         LEGACY_NAME="$2"; shift 2 ;;
    --display)      LEGACY_DISPLAY="$2"; shift 2 ;;
    --url)          LEGACY_URL="$2"; shift 2 ;;
    --mmproj-url)   LEGACY_MMPROJ_URL="$2"; shift 2 ;;
    --mtp-url)      LEGACY_MTP_URL="$2"; shift 2 ;;
    --mtp-file)     LEGACY_MTP_FILE="$2"; shift 2 ;;
    *)              die "Unknown option: $1" ;;
  esac
done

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
  if [[ -n "$extracted_dir" ]] && [[ -e "$extracted_dir/bin/llama-server" ]]; then
    cp -a "$extracted_dir"/. "$LLAMACPP_DIR/"
  elif [[ -e "$tmp_dir/bin/llama-server" ]]; then
    cp -a "$tmp_dir"/. "$LLAMACPP_DIR/"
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
# Strip internal URI scheme: @url:`...` → ...
# ---------------------------------------------------------------------------
clean_url() {
  local raw="$1"
  local cleaned
  cleaned="$(printf '%s' "$raw" | sed -E 's/^@url:`?//i; s/^`//; s/`$//; s/^[[:space:]]+//; s/[[:space:]]+$//')"
  printf '%s' "$cleaned"
}

# ---------------------------------------------------------------------------
# Interactive prompt helper
# ---------------------------------------------------------------------------
prompt() {
  local text="$1"
  local default="$2"
  if [[ -n "$default" ]]; then
    read -rp "$text [$default]: " answer
    echo "${answer:-$default}"
  else
    read -rp "$text: " answer
    echo "$answer"
  fi
}

# ---------------------------------------------------------------------------
# Download model
# ---------------------------------------------------------------------------
download_model() {
  local model_dir="$1" model_file="$2" model_url="$3" \
        mmproj_file="$4" mmproj_url="$5" \
        mtp_file="$6" mtp_url="$7" display_name="$8"

  mkdir -p "$model_dir"

  if [[ ! -s "$model_dir/$model_file" ]]; then
    log "Downloading $display_name model…"
    fetch -C - -o "$model_dir/$model_file" "$model_url" \
      || { warn "Model download failed: $model_file"; return 1; }
  else
    log "Model already present: $model_file"
  fi

  if [[ -n "$mmproj_url" ]]; then
    if [[ ! -s "$model_dir/$mmproj_file" ]]; then
      log "Downloading $display_name mmproj…"
      fetch -C - -o "$model_dir/$mmproj_file" "$mmproj_url" 2>/dev/null || {
        log "  mmproj not available — running text-only."
      }
    else
      log "mmproj already present: $mmproj_file"
    fi
  fi

  if [[ -n "$mtp_url" ]]; then
    if [[ ! -s "$model_dir/$mtp_file" ]]; then
      log "Downloading $display_name MTP draft…"
      fetch -C - -o "$model_dir/$mtp_file" "$mtp_url" 2>/dev/null || {
        log "  MTP draft not available — continuing without MTP."
      }
    else
      log "MTP draft already present: $mtp_file"
    fi
  fi
}

# ---------------------------------------------------------------------------
# Start server
# ---------------------------------------------------------------------------
start_model() {
  local model_dir="$1" model_file="$2" mmproj_file="$3" mtp_file="$4"
  local context="$5" temp="$6" top_p="$7" top_k="$8"
  local cache_type_k="$9" cache_type_v="${10}"
  local batch_size="${11}" ubatch_size="${12}"
  local host="${13}"
  local reasoning="${14}" reasoning_budget="${15}"
  local enable_thinking="${16}" flash_attn="${17}"
  local min_p="${18:-}" repeat_penalty="${19:-}"
  local model_name="${20:-}" display_name="${21:-}"

  if [[ ! -s "$model_dir/$model_file" ]]; then
    die "Model file missing: $model_dir/$model_file"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"

  log "Starting llama-server ($display_name)…"
  log "  Model: $model_dir/$model_file"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: $context"

  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  log "  Backend: $backend_label"

  local mmproj_args=()
  if [[ -n "$mmproj_file" ]] && [[ -s "$model_dir/$mmproj_file" ]]; then
    mmproj_args=(--mmproj "$model_dir/$mmproj_file")
    log "  Vision: on ($mmproj_file)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local extra_args=()
  [[ -n "$min_p" ]] && extra_args+=(--min-p "$min_p")
  [[ -n "$repeat_penalty" ]] && extra_args+=(--repeat-penalty "$repeat_penalty")

  local exec_cmd=(
    llama-server
    -m "$model_dir/$model_file"
    "${mmproj_args[@]+"${mmproj_args[@]}"}"
    --alias "$model_name"
    --jinja
    --reasoning-budget "$reasoning_budget"
    --reasoning "$reasoning"
    --chat-template-kwargs "{\"enable_thinking\":$enable_thinking}"
    --flash-attn "$flash_attn"
    -c "$context"
    -n -1
    --cache-type-k "$cache_type_k"
    --cache-type-v "$cache_type_v"
    --batch-size "$batch_size"
    --ubatch-size "$ubatch_size"
    --temp "$temp"
    --top-p "$top_p"
    --top-k "$top_k"
    --host "$host"
    --port "$UNIFIED_PORT"
    --n-gpu-layers 999
    "${extra_args[@]+"${extra_args[@]}"}"
  )

  if [[ -n "$mtp_file" ]]; then
    if [[ -s "$model_dir/$mtp_file" ]]; then
      log "  MTP: on (draft-mtp, $mtp_file)"
      exec_cmd+=(--spec-type draft-mtp --spec-draft-model "$model_dir/$mtp_file")
    else
      log "  MTP: off (draft not found)"
    fi
  fi

  exec "${exec_cmd[@]}"
}

# ---------------------------------------------------------------------------
# Generate a reusable runner script for this model
# ---------------------------------------------------------------------------
generate_runner() {
  local model_name="$1" display_name="$2" model_url="$3" \
        mmproj_file="$4" mmproj_url="$5" \
        mtp_file="$6" mtp_url="$7" \
        context="$8" temp="$9" top_p="${10}" top_k="${11}" \
        cache_type_k="${12}" cache_type_v="${13}" \
        batch_size="${14}" ubatch_size="${15}" \
        host="${16}" \
        reasoning="${17}" reasoning_budget="${18}" \
        enable_thinking="${19}" flash_attn="${20}" \
        min_p="${21}" repeat_penalty="${22}" \
        backend_label="${23}"

  local runner_script="$WORKDIR/run_${model_name}.sh"

  # Write the runner script: header + functions (quoted heredoc = no expansion)
  # then append baked-in parameters (unquoted heredoc = variables expanded now)
  cat > "$runner_script" << 'RUNNER_EOF'
#!/usr/bin/env bash
# ============================================================================
# AI-Builder — Reusable Model Runner (generated by build_model_script_linux.sh)
# This script is idempotent: llama.cpp and model downloads are skipped if
# already present. Just re-run this script to start the server.
# ============================================================================

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WORKDIR="$(cd "$(dirname "$0")" && pwd)"
LLAMACPP_DIR="$WORKDIR/llama.cpp-bin"
MODEL_BASE_DIR="$WORKDIR/models"

LLAMACPP_TAG="${LLAMACPP_TAG:-b13802}"
UNIFIED_PORT="${LLAMA_SERVER_PORT:-8080}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log()  { printf "\033[1;34m[llama_server]\033[0m %s\n" "$*"; }
warn() { printf "\033[1;33m[warn] \033[0m %s\n" "$*"; }
die()  { printf "\033[1;31m[error]\033[0m %s\n" "$*" >&2; exit 1; }

CURL_EXTRA=()
if [[ "${INSECURE_TLS:-1}" != "0" ]]; then
  log "INSECURE_TLS=1 — certificate verification is DISABLED."
  CURL_EXTRA+=(-k)
fi
fetch() { curl -fSL "${CURL_EXTRA[@]}" "$@"; }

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
  if [[ -n "$extracted_dir" ]] && [[ -e "$extracted_dir/bin/llama-server" ]]; then
    cp -a "$extracted_dir"/. "$LLAMACPP_DIR/"
  elif [[ -e "$tmp_dir/bin/llama-server" ]]; then
    cp -a "$tmp_dir"/. "$LLAMACPP_DIR/"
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

  log "llama-server installed (tag: $tag, backend: $backend_label)."
}

# ---------------------------------------------------------------------------
# GPU detection (baked in at generation time)
# ---------------------------------------------------------------------------
HAS_CUDA_GPU=false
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
# Download model
# ---------------------------------------------------------------------------
download_model() {
  local model_dir="$1" model_file="$2" model_url="$3" \
        mmproj_file="$4" mmproj_url="$5" \
        mtp_file="$6" mtp_url="$7" display_name="$8"

  mkdir -p "$model_dir"

  if [[ ! -s "$model_dir/$model_file" ]]; then
    log "Downloading $display_name model…"
    fetch -C - -o "$model_dir/$model_file" "$model_url" \
      || { warn "Model download failed: $model_file"; return 1; }
  else
    log "Model already present: $model_file"
  fi

  if [[ -n "$mmproj_url" ]]; then
    if [[ ! -s "$model_dir/$mmproj_file" ]]; then
      log "Downloading $display_name mmproj…"
      fetch -C - -o "$model_dir/$mmproj_file" "$mmproj_url" 2>/dev/null || {
        log "  mmproj not available — running text-only."
      }
    else
      log "mmproj already present: $mmproj_file"
    fi
  fi

  if [[ -n "$mtp_url" ]]; then
    if [[ ! -s "$model_dir/$mtp_file" ]]; then
      log "Downloading $display_name MTP draft…"
      fetch -C - -o "$model_dir/$mtp_file" "$mtp_url" 2>/dev/null || {
        log "  MTP draft not available — continuing without MTP."
      }
    else
      log "MTP draft already present: $mtp_file"
    fi
  fi
}

# ---------------------------------------------------------------------------
# Start server
# ---------------------------------------------------------------------------
start_model() {
  local model_dir="$1" model_file="$2" mmproj_file="$3" mtp_file="$4"
  local context="$5" temp="$6" top_p="$7" top_k="$8"
  local cache_type_k="$9" cache_type_v="${10}"
  local batch_size="${11}" ubatch_size="${12}"
  local host="${13}"
  local reasoning="${14}" reasoning_budget="${15}"
  local enable_thinking="${16}" flash_attn="${17}"
  local min_p="${18:-}" repeat_penalty="${19:-}"
  local model_name="${20:-}" display_name="${21:-}"

  if [[ ! -s "$model_dir/$model_file" ]]; then
    die "Model file missing: $model_dir/$model_file"
  fi

  export PATH="$LLAMACPP_DIR/bin:$LLAMACPP_DIR:$PATH"

  log "Starting llama-server ($display_name)…"
  log "  Model: $model_dir/$model_file"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: $context"
  log "  Backend: $backend_label"

  local mmproj_args=()
  if [[ -n "$mmproj_file" ]] && [[ -s "$model_dir/$mmproj_file" ]]; then
    mmproj_args=(--mmproj "$model_dir/$mmproj_file")
    log "  Vision: on ($mmproj_file)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  local extra_args=()
  [[ -n "$min_p" ]] && extra_args+=(--min-p "$min_p")
  [[ -n "$repeat_penalty" ]] && extra_args+=(--repeat-penalty "$repeat_penalty")

  local exec_cmd=(
    llama-server
    -m "$model_dir/$model_file"
    "${mmproj_args[@]+"${mmproj_args[@]}"}"
    --alias "$model_name"
    --jinja
    --reasoning-budget "$reasoning_budget"
    --reasoning "$reasoning"
    --chat-template-kwargs "{\"enable_thinking\":$enable_thinking}"
    --flash-attn "$flash_attn"
    -c "$context"
    -n -1
    --cache-type-k "$cache_type_k"
    --cache-type-v "$cache_type_v"
    --batch-size "$batch_size"
    --ubatch-size "$ubatch_size"
    --temp "$temp"
    --top-p "$top_p"
    --top-k "$top_k"
    --host "$host"
    --port "$UNIFIED_PORT"
    --n-gpu-layers 999
    "${extra_args[@]+"${extra_args[@]}"}"
  )

  if [[ -n "$mtp_file" ]]; then
    if [[ -s "$model_dir/$mtp_file" ]]; then
      log "  MTP: on (draft-mtp, $mtp_file)"
      exec_cmd+=(--spec-type draft-mtp --spec-draft-model "$model_dir/$mtp_file")
    else
      log "  MTP: off (draft not found)"
    fi
  fi

  exec "${exec_cmd[@]}"
}

# ---------------------------------------------------------------------------
# Main — idempotent: skips downloads if already present
# ---------------------------------------------------------------------------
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

RUNNER_EOF

  # Now append the baked-in model parameters (UNQUOTED heredoc — variables expand now)
  cat >> "$runner_script" << RUNNER_PARAMS

# Baked-in model parameters
MODEL_NAME="${model_name:-}"
MODEL_URL="${model_url%%\?*}"
MODEL_FILE="$(basename "${model_url:-}" | sed 's/\\?.*//')"
DISPLAY_NAME="${display_name:-}"
MMPROJ_FILE="${mmproj_file:-}"
MMPROJ_URL="${mmproj_url%%\?*}"
MTP_FILE="${mtp_file:-}"
MTP_URL="${mtp_url%%\?*}"
CONTEXT="${context:-}"
TEMP="${temp:-}"
TOP_P="${top_p:-}"
TOP_K="${top_k:-}"
CACHE_TYPE_K="${cache_type_k:-}"
CACHE_TYPE_V="${cache_type_v:-}"
BATCH_SIZE="${batch_size:-}"
UBATCH_SIZE="${ubatch_size:-}"
HOST="${host:-}"
REASONING="${reasoning:-}"
REASONING_BUDGET="${reasoning_budget:-}"
ENABLE_THINKING="${enable_thinking:-}"
FLASH_ATTN="${flash_attn:-}"
MIN_P="${min_p:-}"
REPEAT_PENALTY="${repeat_penalty:-}"

detect_cuda_gpu
install_prereqs
install_llamacpp

model_dir="$MODEL_BASE_DIR/$MODEL_NAME"
mkdir -p "$model_dir"

download_model "$model_dir" "$MODEL_FILE" "$MODEL_URL" \
  "$MMPROJ_FILE" "$MMPROJ_URL" "$MTP_FILE" "$MTP_URL" "$DISPLAY_NAME"

start_model "$model_dir" "$MODEL_FILE" "$MMPROJ_FILE" "$MTP_FILE" \
  "$CONTEXT" "$TEMP" "$TOP_P" "$TOP_K" \
  "$CACHE_TYPE_K" "$CACHE_TYPE_V" \
  "$BATCH_SIZE" "$UBATCH_SIZE" \
  "$HOST" \
  "$REASONING" "$REASONING_BUDGET" \
  "$ENABLE_THINKING" "$FLASH_ATTN" \
  "$MIN_P" "$REPEAT_PENALTY" \
  "$MODEL_NAME" "$DISPLAY_NAME"
RUNNER_PARAMS

  chmod +x "$runner_script"
  log "Generated reusable runner: $runner_script"
  echo ""
  echo "To start this model in the future, just run:"
  echo "  ./run_${model_name}.sh"
  echo ""
}

# ---------------------------------------------------------------------------
# Interactive interview
# ---------------------------------------------------------------------------
run_interactive() {
  local model_name display_name model_url mmproj_url mtp_url mtp_file
  local context temp top_p top_k cache_type_k cache_type_v
  local batch_size ubatch_size min_p repeat_penalty
  local host reasoning reasoning_budget enable_thinking flash_attn

  model_url="$(prompt "GGUF model URL" "")"
  [[ -n "$model_url" ]] || die "Model URL is required."
  model_url="$(clean_url "$model_url")"
  [[ -n "$model_url" ]] || die "Model URL is required."

  # Auto-derive model key and display name from URL filename
  local _derived_file
  _derived_file="$(basename "$model_url" | sed 's/\?.*//')"
  local _base="${_derived_file%.gguf}"
  _base="${_base%.bin}"
  local _auto_key
  _auto_key="$(echo "$_base" | tr '[:upper:]' '[:lower:]' | tr ' ' '_' | sed 's/[^a-z0-9_-]//g')"
  local _auto_display
  _auto_display="$(echo "$_base" | sed 's/-/ /g; s/\b\(.\)/\u\1/g')"
  model_name="$(prompt "Model key (lowercase, e.g. mistral7b) [$_auto_key]" "$_auto_key")"
  display_name="$(prompt "Display name (e.g. Mistral 7B Instruct) [$_auto_display]" "$_auto_display")"

  mmproj_url="$(prompt "mmproj URL (press Enter to skip)" "")"
  if [[ -n "$mmproj_url" ]]; then
    mmproj_url="$(clean_url "$mmproj_url")"
  fi

  mtp_url="$(prompt "MTP draft URL (press Enter to skip)" "")"
  if [[ -n "$mtp_url" ]]; then
    mtp_url="$(clean_url "$mtp_url")"
  fi
  if [[ -z "$mtp_file" ]] && [[ -n "$mtp_url" ]]; then
    mtp_file="$(basename "$mtp_url" | sed 's/\?.*//')"
  fi

  echo ""
  echo "=== Server Parameters ==="
  context="$(prompt "Context size" "262144")"
  temp="$(prompt "Temperature" "0.7")"
  top_p="$(prompt "Top-p" "0.8")"
  top_k="$(prompt "Top-k" "50")"
  cache_type_k="$(prompt "KV cache type (k)" "q8_0")"
  cache_type_v="$(prompt "KV cache type (v)" "q8_0")"
  batch_size="$(prompt "Batch size" "512")"
  ubatch_size="$(prompt "Micro-batch size" "512")"
  min_p="$(prompt "Min-p (optional, press Enter to skip)" "")"
  repeat_penalty="$(prompt "Repeat penalty (optional, press Enter to skip)" "")"
  host="$(prompt "Host" "0.0.0.0")"
  reasoning="$(prompt "Reasoning mode" "off")"
  reasoning_budget="$(prompt "Reasoning budget (tokens)" "0")"
  enable_thinking="$(prompt "Enable thinking tags" "false")"
  flash_attn="$(prompt "Flash attention" "on")"

  local model_file mmproj_file
  model_file="$(basename "$model_url" | sed 's/\?.*//')"
  mmproj_file=""
  if [[ -n "$mmproj_url" ]]; then
    mmproj_file="$(basename "$mmproj_url" | sed 's/\?.*//')"
  fi

  # Safety-net: auto-derive if somehow model_name is still empty
  if [[ -z "$model_name" ]]; then
    local base="${model_file%.gguf}"
    base="${base%.bin}"
    model_name="$(echo "$base" | tr '[:upper:]' '[:lower:]' | tr ' ' '_' | sed 's/[^a-z0-9_-]//g')"
    display_name="$(echo "$base" | sed 's/-/ /g; s/\b\(.\)/\u\1/g')"
  fi

  local model_dir="$MODEL_BASE_DIR/$model_name"

  detect_cuda_gpu
  install_prereqs
  install_llamacpp
  download_model "$model_dir" "$model_file" "$model_url" \
    "$mmproj_file" "$mmproj_url" "$mtp_file" "$mtp_url" "$display_name" \
    || die "Model download failed — aborting."

  # Generate the reusable runner script
  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  generate_runner "$model_name" "$display_name" "$model_url" \
    "$mmproj_file" "$mmproj_url" "$mtp_file" "$mtp_url" \
    "$context" "$temp" "$top_p" "$top_k" \
    "$cache_type_k" "$cache_type_v" \
    "$batch_size" "$ubatch_size" \
    "$host" \
    "$reasoning" "$reasoning_budget" \
    "$enable_thinking" "$flash_attn" \
    "$min_p" "$repeat_penalty" \
    "$backend_label"

  # Now start the server (same as legacy mode, but with interactive params)
  start_model "$model_dir" "$model_file" "$mmproj_file" "$mtp_file" \
    "$context" "$temp" "$top_p" "$top_k" \
    "$cache_type_k" "$cache_type_v" \
    "$batch_size" "$ubatch_size" \
    "$host" \
    "$reasoning" "$reasoning_budget" \
    "$enable_thinking" "$flash_attn" \
    "$min_p" "$repeat_penalty" \
    "$model_name" "$display_name"
}

# ---------------------------------------------------------------------------
# Legacy single-model mode (backward-compatible)
# ---------------------------------------------------------------------------
run_legacy() {
  local model_name="$1" display="$2" model_url="$3"
  local mmproj_url="${4:-}" mtp_url="${5:-}" mtp_file="${6:-}"

  if [[ -z "$mtp_file" ]] && [[ -n "$mtp_url" ]]; then
    mtp_file="$(basename "$mtp_url" | sed 's/\?.*//')"
  fi

  local model_file mmproj_file
  model_file="$(basename "$model_url" | sed 's/\?.*//')"
  mmproj_file=""
  if [[ -n "$mmproj_url" ]]; then
    mmproj_file="$(basename "$mmproj_url" | sed 's/\?.*//')"
  fi

  local model_dir="$MODEL_BASE_DIR/$model_name"

  local context="262144" temp="0.7" top_p="0.8" top_k="50"
  local cache_type_k="q8_0" cache_type_v="q8_0"
  local batch_size="512" ubatch_size="512"
  local host="0.0.0.0"
  local reasoning="off" reasoning_budget="0"
  local enable_thinking="false" flash_attn="on"
  local min_p="" repeat_penalty=""

  detect_cuda_gpu
  install_prereqs
  install_llamacpp
  download_model "$model_dir" "$model_file" "$model_url" \
    "$mmproj_file" "$mmproj_url" "$mtp_file" "$mtp_url" "$display" \
    || die "Model download failed — aborting."

  # Generate the reusable runner script
  local backend_label="CPU"
  [[ "$HAS_CUDA_GPU" == true ]] && backend_label="CUDA"
  generate_runner "$model_name" "$display" "$model_url" \
    "$mmproj_file" "$mmproj_url" "$mtp_file" "$mtp_url" \
    "$context" "$temp" "$top_p" "$top_k" \
    "$cache_type_k" "$cache_type_v" \
    "$batch_size" "$ubatch_size" \
    "$host" \
    "$reasoning" "$reasoning_budget" \
    "$enable_thinking" "$flash_attn" \
    "$min_p" "$repeat_penalty" \
    "$backend_label"

  start_model "$model_dir" "$model_file" "$mmproj_file" "$mtp_file" \
    "$context" "$temp" "$top_p" "$top_k" \
    "$cache_type_k" "$cache_type_v" \
    "$batch_size" "$ubatch_size" \
    "$host" \
    "$reasoning" "$reasoning_budget" \
    "$enable_thinking" "$flash_attn" \
    "$min_p" "$repeat_penalty" \
    "$model_name" "$display"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if [[ -n "$LEGACY_NAME" ]] && [[ -n "$LEGACY_URL" ]]; then
  run_legacy "$LEGACY_NAME" "${LEGACY_DISPLAY:-$LEGACY_NAME}" "$LEGACY_URL" \
    "$LEGACY_MMPROJ_URL" "$LEGACY_MTP_URL" "$LEGACY_MTP_FILE"
else
  run_interactive
fi
