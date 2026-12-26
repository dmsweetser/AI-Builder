#!/usr/bin/env bash
# ============================================================================
# AI-Builder — llama.cpp Server (macOS — Apple Silicon)
# ============================================================================
# Downloads pre-built llama.cpp release, downloads the requested model(s), and
# starts llama-server in the foreground.
#
# GPU: Metal (Apple Silicon — always available)
#
# Usage:
#   ./scripts/llama_server_macOs.sh              # interactive menu
#   ./scripts/llama_server_macOs.sh ministral    # start Ministral-3-14B
#   ./scripts/llama_server_macOs.sh devstral     # start Devstral-Small-2-24B
#   ./scripts/llama_server_macOs.sh gemma4       # start Gemma-4-26B-A4B-it
#   ./scripts/llama_server_macOs.sh gemma4_small # start Gemma-4-E4B-it
#   ./scripts/llama_server_macOs.sh gemma4_e2b   # start Gemma-4-E2B-it
#   ./scripts/llama_server_macOs.sh qwen36       # start Qwen3.6-35B-A3B
#   ./scripts/llama_server_macOs.sh lfm3vl       # start LFM3-VL-2B
#   ./scripts/llama_server_macOs.sh all          # download all models (don't start)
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
fetch() { curl -fSL ${CURL_EXTRA[@]+"${CURL_EXTRA[@]}"} "$@"; }

# ---------------------------------------------------------------------------
# Platform check
# ---------------------------------------------------------------------------
[[ "$(uname -s)" == "Darwin" ]] || die "This script targets macOS (Darwin)."
[[ "$(uname -m)" == "arm64" ]] || die "Apple Silicon (arm64) required."

check_prereqs() {
  command -v curl >/dev/null 2>&1 || die "curl is required (part of macOS by default)."
  command -v tar  >/dev/null 2>&1 || die "tar is required (part of macOS by default)."
}

check_memory_ministral() {
  local ram_gb
  ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  if [[ "$ram_gb" -gt 0 ]] && [[ "$ram_gb" -lt 32 ]]; then
    warn "This Mac reports ${ram_gb} GB unified memory; Ministral-3-14B at Q4_K_M with a 262144-token context typically wants >= 32 GB. Consider a smaller context or quant."
  fi
}
check_memory_devstral() {
  local ram_gb
  ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  if [[ "$ram_gb" -gt 0 ]] && [[ "$ram_gb" -lt 32 ]]; then
    warn "This Mac reports ${ram_gb} GB unified memory; Devstral-Small-2-24B at Q4_K_M with a 262144-token context typically wants >= 32 GB. Consider a smaller context or quant."
  fi
}
check_memory_gemma4() {
  local ram_gb
  ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  if [[ "$ram_gb" -gt 0 ]] && [[ "$ram_gb" -lt 24 ]]; then
    warn "This Mac reports ${ram_gb} GB unified memory; Gemma-4-26B-A4B with a 262144-token context typically wants >= 24 GB. Consider a smaller context or quant."
  fi
}
check_memory_gemma4_small() {
  local ram_gb
  ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  if [[ "$ram_gb" -gt 0 ]] && [[ "$ram_gb" -lt 24 ]]; then
    warn "This Mac reports ${ram_gb} GB unified memory; Gemma-4-E4B-it with a 131072-token context typically wants >= 24 GB. Consider a smaller context or quant."
  fi
}
check_memory_gemma4_e2b() {
  local ram_gb
  ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  if [[ "$ram_gb" -gt 0 ]] && [[ "$ram_gb" -lt 24 ]]; then
    warn "This Mac reports ${ram_gb} GB unified memory; Gemma-4-E2B-it with a 131072-token context typically wants >= 24 GB. Consider a smaller context or quant."
  fi
}
check_memory_qwen36() {
  local ram_gb
  ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  if [[ "$ram_gb" -gt 0 ]] && [[ "$ram_gb" -lt 32 ]]; then
    warn "This Mac reports ${ram_gb} GB unified memory; Qwen3.6-35B-A3B at IQ4_XS with a 262144-token context typically wants >= 32 GB. Consider a smaller context or quant."
  fi
}
check_memory_lfm3vl() {
  local ram_gb
  ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1024 / 1024 / 1024 ))
  if [[ "$ram_gb" -gt 0 ]] && [[ "$ram_gb" -lt 24 ]]; then
    warn "This Mac reports ${ram_gb} GB unified memory; LFM3-VL-2B with a 131072-token context typically wants >= 24 GB. Consider a smaller context or quant."
  fi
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

  local archive_url="https://github.com/ggml-org/llama.cpp/releases/download/$tag/llama-${tag}-bin-macos-arm64.tar.gz"
  local tmp_dir
  tmp_dir=$(mktemp -d)

  trap 'rm -rf "$tmp_dir"' EXIT

  fetch -o "$tmp_dir/llama.tar.gz" "$archive_url" \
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

  log "Starting llama-server (Ministral-3-14B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"
  log "  Backend: Metal"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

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

  log "Starting llama-server (Devstral-Small-2-24B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"
  log "  Backend: Metal"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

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

  log "Starting llama-server (Gemma-4-26B-A4B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"
  log "  Backend: Metal"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  # Gemma-4-26B-A4B: MTP optional
  if [[ -s "$MODEL_DIR/$MTP_FILE" ]]; then
    log "  MTP: on (draft-mtp, mtp-gemma-4-26B-A4B-it.gguf)"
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
      --batch-size 512 \
      --ubatch-size 512 \
      --temp 0.7 \
      --top-p 0.9 \
      --top-k 50 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT" \
      --n-gpu-layers 999
  else
    log "  MTP: off (draft not found)"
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
      --batch-size 512 \
      --ubatch-size 512 \
      --temp 0.7 \
      --top-p 0.9 \
      --top-k 50 \
      --host 0.0.0.0 \
      --port "$UNIFIED_PORT" \
      --n-gpu-layers 999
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

  log "Starting llama-server (Gemma-4-E4B-it)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 131072"
  log "  Backend: Metal"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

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

  log "Starting llama-server (Gemma-4-E2B-it)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 131072"
  log "  Backend: Metal"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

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

  log "Starting llama-server (Qwen3.6-35B-A3B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 262144"
  log "  Backend: Metal"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

  # Qwen3.6-35B-A3B: MTP optional
  if [[ -s "$MODEL_DIR/$MTP_FILE" ]]; then
    log "  MTP: on (draft-mtp, Qwen3.6-35B-A3B-MTP-draft.gguf)"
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
    log "  MTP: off (draft not found)"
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

  log "Starting llama-server (LFM3-VL-2B)…"
  log "  Model: $MODEL_DIR/$MODEL_FILE"
  log "  Port:  $UNIFIED_PORT"
  log "  Context: 131072"
  log "  Backend: Metal"

  local mmproj_args=()
  if [[ -s "$MODEL_DIR/$MMPROJ_FILE" ]]; then
    mmproj_args=(--mmproj "$MODEL_DIR/$MMPROJ_FILE")
    log "  Vision: on ($MMPROJ_FILE)"
  else
    log "  Vision: off (no mmproj found)"
  fi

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
  echo "  AI-Builder — llama.cpp Server (macOS)" >&2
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

  check_prereqs

  if [[ -z "$selected" ]]; then
    selected="$(show_menu)"
  fi

  case "$selected" in
    ministral)
      install_llamacpp
      download_ministral || die "Model download failed — aborting."
      check_memory_ministral
      start_ministral
      ;;
    devstral)
      install_llamacpp
      download_devstral || die "Model download failed — aborting."
      check_memory_devstral
      start_devstral
      ;;
    gemma4)
      install_llamacpp
      download_gemma4 || die "Model download failed — aborting."
      check_memory_gemma4
      start_gemma4
      ;;
    gemma4_small)
      install_llamacpp
      download_gemma4_small || die "Model download failed — aborting."
      check_memory_gemma4_small
      start_gemma4_small
      ;;
    gemma4_e2b)
      install_llamacpp
      download_gemma4_e2b || die "Model download failed — aborting."
      check_memory_gemma4_e2b
      start_gemma4_e2b
      ;;
    qwen36)
      install_llamacpp
      download_qwen36 || die "Model download failed — aborting."
      check_memory_qwen36
      start_qwen36
      ;;
    lfm3vl)
      install_llamacpp
      download_lfm3vl || die "Model download failed — aborting."
      check_memory_lfm3vl
      start_lfm3vl
      ;;
    all)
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
