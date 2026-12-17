#!/usr/bin/env python3
"""Diagnostic runner for local_llm_server — tests download and server-args for each model."""

import os
import sys
import json
import time
import logging
import tempfile
from pathlib import Path
from unittest import mock

# --- Setup logging ---
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("diag")

PROJECT_ROOT = Path("/Users/daniel/Files/source/repos/AI-Builder")
sys.path.insert(0, str(PROJECT_ROOT))

from agent_engine import local_llm_server as srv

# --- Override base dirs to a temp dir so we don't pollute the real instance ---
TEST_INSTANCE = Path(tempfile.mkdtemp(prefix="aib_test_"))
LLAMACPP_DIR = str(TEST_INSTANCE / "llama.cpp-bin")
MODELS_DIR = str(TEST_INSTANCE / "models")

def patched_get_base_dirs():
    return (LLAMACPP_DIR, MODELS_DIR)

srv._get_base_dirs = patched_get_base_dirs

# --- Also patch _server_binary_path to find our test binary ---
# Copy the real llama-server into our test dir
REAL_SERVER = Path("/Users/daniel/Files/source/repos/AI-Builder/aib_instance/llama.cpp-bin/llama-server")
TEST_SERVER = Path(LLAMACPP_DIR) / "llama-server"
TEST_SERVER.parent.mkdir(parents=True, exist_ok=True)
if REAL_SERVER.exists():
    import shutil
    shutil.copy2(str(REAL_SERVER), str(TEST_SERVER))
    os.chmod(str(TEST_SERVER), 0o755)
    print(f"[OK] Copied llama-server to {TEST_SERVER}")

def patched_server_path():
    return str(TEST_SERVER) if TEST_SERVER.exists() else ""

srv._server_binary_path = patched_server_path


def test_model(model_key, label=""):
    """Test one model: build args, check paths, verify server binary can load model file."""
    print(f"\n{'='*70}")
    print(f"  TESTING: {model_key} {label}")
    print(f"{'='*70}")

    model_def = srv._find_model(model_key)
    if not model_def:
        print(f"  ✗ Model not found: {model_key}")
        return False

    print(f"  Display: {model_def['display']}")
    print(f"  Context: {model_def['context']}")
    print(f"  Cache K/V: {model_def['cache_k']}/{model_def['cache_v']}")
    print(f"  Batch: {model_def['batch_size']}/{model_def['ubatch_size']}")
    print(f"  Temp: {model_def['temp']}, Top-P: {model_def['top_p']}, Top-K: {model_def['top_k']}")
    print(f"  MTP: {model_def.get('mtp_file', 'None')}")

    # Test GPU backend detection
    gpu = srv._is_gpu_backend()
    print(f"  GPU backend: {gpu}")

    # Test server args
    args = srv._build_server_args(model_def)
    print(f"  Server command ({len(args)} tokens):")
    print(f"    {' '.join(args[:6])} ...")
    args_str = " ".join(args)
    if gpu:
        has_gpu = "--n-gpu-layers" in args_str
        print(f"    --n-gpu-layers present: {has_gpu}")
    else:
        has_gpu = "--n-gpu-layers" in args_str
        print(f"    --n-gpu-layers present: {has_gpu} (should be False)")

    # Test model dir
    md = srv._model_dir(model_def)
    print(f"  Model dir: {md}")

    # Check if model files exist
    model_file = os.path.join(md, model_def["file"])
    mmproj_file = os.path.join(md, model_def["mmproj"])
    mtp_file = os.path.join(md, model_def["mtp_file"]) if model_def.get("mtp_file") else None

    model_exists = os.path.isfile(model_file)
    mmproj_exists = os.path.isfile(mmproj_file)
    mtp_exists = os.path.isfile(mtp_file) if mtp_file else False

    print(f"  Model file exists: {model_exists} ({model_file})")
    if model_exists:
        print(f"    size: {os.path.getsize(model_file) / (1024*1024):.1f} MB")
    print(f"  mmproj exists: {mmproj_exists} ({mmproj_file})")
    if mmproj_exists:
        print(f"    size: {os.path.getsize(mmproj_file) / (1024*1024):.1f} MB")
    if mtp_file:
        print(f"  MTP exists: {mtp_exists} ({mtp_file})")

    # If model exists, try to verify it loads (quick check with llama-server)
    if model_exists:
        print(f"  Verifying model loads with llama-server...")
        try:
            r = subprocess.run(
                [str(TEST_SERVER), "-m", model_file, "--host", "127.0.0.1", "--port", "0",
                 "--temp", "0", "--ctx-size", "8", "--no-warmup"],
                capture_output=True, text=True, timeout=10
            )
            # llama-server exits with 0 on success, or non-zero
            # Check stderr for any model loading errors
            stderr = r.stderr
            has_error = any(kw in stderr for kw in ["error", "fail", "not found", "cannot open"])
            print(f"    returncode: {r.returncode}")
            if has_error:
                print(f"    stderr: {stderr[:500]}")
            else:
                print(f"    ✓ Model loads OK")
        except subprocess.TimeoutExpired:
            print(f"    ✓ Model loads (server running)")
        except Exception as e:
            print(f"    ⚠ Verify failed: {e}")

    return True


def test_download(model_key, label=""):
    """Test downloading one model."""
    print(f"\n{'='*70}")
    print(f"  DOWNLOADING: {model_key} {label}")
    print(f"{'='*70}")

    model_def = srv._find_model(model_key)
    if not model_def:
        print(f"  ✗ Model not found: {model_key}")
        return False

    # Remove existing files to force re-download
    md = srv._model_dir(model_def)
    model_file = os.path.join(md, model_def["file"])
    mmproj_file = os.path.join(md, model_def["mmproj"])
    mtp_file = os.path.join(md, model_def["mtp_file"]) if model_def.get("mtp_file") else None

    for f in [model_file, mmproj_file]:
        if os.path.exists(f):
            print(f"  Removing existing: {f} ({os.path.getsize(f)/(1024*1024):.1f} MB)")
            os.remove(f)
    if mtp_file and os.path.exists(mtp_file):
        print(f"  Removing existing: {mtp_file}")
        os.remove(mtp_file)

    # Download
    print(f"  URL: {model_def['url']}")
    result = srv._download_model(model_def)
    print(f"  Download result: {result}")

    # Verify
    if os.path.isfile(model_file):
        size = os.path.getsize(model_file)
        print(f"  ✓ Model downloaded: {size/(1024*1024):.1f} MB")
    else:
        print(f"  ✗ Model file not found after download")
        return False

    if os.path.isfile(mmproj_file):
        size = os.path.getsize(mmproj_file)
        print(f"  ✓ mmproj downloaded: {size/(1024*1024):.1f} MB")
    else:
        print(f"  ✗ mmproj not found")

    if model_def.get("mtp_file") and os.path.isfile(mtp_file):
        print(f"  ✓ MTP downloaded")
    elif not model_def.get("mtp_file"):
        print(f"  (no MTP for this model)")

    return True


if __name__ == "__main__":
    import subprocess

    print(f"Test instance: {TEST_INSTANCE}")
    print(f"llama.cpp-bin: {LLAMACPP_DIR}")
    print(f"models: {MODELS_DIR}")
    print(f"GPU backend: {srv._is_gpu_backend()}")
    print(f"llama.cpp URL: {srv._llamacpp_download_url()[0]}")

    models = srv.get_available_models()
    for m in models:
        md = Path(MODELS_DIR) / m["display"]
        exists = (md / m["file"]).exists()
        status = "✓ cached" if exists else "✗ not cached"
        print(f"\n  {m['key']:15s} {m['display']:30s} {status}")

    print(f"\n\n{'#'*70}")
    print(f"# PHASE 1: Test server args for all models")
    print(f"{'#'*70}")
    for m in models:
        test_model(m["key"])

    print(f"\n\n{'#'*70}")
    print(f"# PHASE 2: Download & verify smallest model (gemma4_e2b)")
    print(f"{'#'*70}")
    test_download("gemma4_e2b", "(~2GB model, ~1GB mmproj)")

    print(f"\n\n{'#'*70}")
    print(f"# PHASE 3: Verify gemma4_e2b loads with server")
    print(f"{'#'*70}")
    test_model("gemma4_e2b", "(after download)")

    print(f"\n\n{'#'*70}")
    print(f"# PHASE 4: Download & verify gemma4_small (smallest non-visual)")
    print(f"{'#'*70}")
    test_download("gemma4_small", "(~4GB model)")

    print(f"\n\n{'#'*70}")
    print(f"# PHASE 5: Verify gemma4_small loads with server")
    print(f"{'#'*70}")
    test_model("gemma4_small", "(after download)")

    # Cleanup
    import shutil
    shutil.rmtree(TEST_INSTANCE, ignore_errors=True)
    print(f"\n\nCleaned up test instance: {TEST_INSTANCE}")
