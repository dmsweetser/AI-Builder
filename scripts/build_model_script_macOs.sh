#!/usr/bin/env bash
# ============================================================================
# AI-Builder — Model Script Builder (macOS)
# Interactive: prompts for model URL, name, context size, etc.
# Downloads llama.cpp, downloads the model, starts the server.
#
# Usage:
#   ./build_model_script_macOs.sh                          # interactive prompts
#   ./build_model_script_macOs.sh --name <key> --url <url> # non-interactive
# ============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WORKDIR="$(cd "$(dirname "$0")" && pwd)"
LLAMACPP_DIR="$WORKDIR/llama.cpp-bin"
MODEL_BASE_DIR="$WORKDIR/models"

LLAMACPP_TAG="${LLAMACPP_TAG:-b12387}"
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
fetch() { curl -fSL "${CURL_EXTRA[@]+\"${CURL_EXTRA[@]}\"}" "$@"; }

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
[[ "$(uname -s)" == "Darwin" ]] || die "This script targets macOS (Darwin)."
[[ "$(uname -m)" == "arm64" ]] || die "Apple Silicon (arm64) required."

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
  log "  Backend: Metal"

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
# Interactive interview
# ---------------------------------------------------------------------------
run_interactive() {
  local model_name display_name model_url mmproj_url mtp_url mtp_file
  local context temp top_p top_k cache_type_k cache_type_v
  local batch_size ubatch_size min_p repeat_penalty
  local host reasoning reasoning_budget enable_thinking flash_attn

  model_name="$(prompt "Model key (lowercase, e.g. mistral7b)" "")"
  [[ -n "$model_name" ]] || die "Model key is required."
  display_name="$(prompt "Display name (e.g. Mistral 7B Instruct)" "$model_name")"
  model_url="$(prompt "GGUF model URL" "")"
  [[ -n "$model_url" ]] || die "Model URL is required."

  mmproj_url="$(prompt "mmproj URL (press Enter to skip)" "")"
  mtp_url="$(prompt "MTP draft URL (press Enter to skip)" "")"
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

  local model_dir="$MODEL_BASE_DIR/$model_name"

  install_llamacpp
  download_model "$model_dir" "$model_file" "$model_url" \
    "$mmproj_file" "$mmproj_url" "$mtp_file" "$mtp_url" "$display_name" \
    || die "Model download failed — aborting."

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

  install_llamacpp
  download_model "$model_dir" "$model_file" "$model_url" \
    "$mmproj_file" "$mmproj_url" "$mtp_file" "$mtp_url" "$display" \
    || die "Model download failed — aborting."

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
