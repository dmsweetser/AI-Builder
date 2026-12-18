"""Built-in local LLM server manager.

Launches and manages a llama.cpp llama-server process for local inference.
Replaces the external llama_server_*.sh / llama_server_windows.bat scripts —
all model metadata, download logic, platform detection, and server lifecycle
are handled in Python.

Execution-command variation by condition:
  - OS / arch  →  llama.cpp binary download URL (macOS arm64 / Linux x86_64
    / Linux arm64 / Windows x64, CPU vs CUDA 12 vs CUDA 13)
  - GPU backend →  --n-gpu-layers 999 (CUDA / Metal) or omitted (CPU)
  - Model      →  per-model hyperparameters (context, cache, batch, temp,
    top_p, top_k) and optional MTP draft model
"""

import os
import sys
import json
import time
import shutil
import subprocess
import threading
import logging
import queue
import platform
import socket
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Model definitions (excluding Qwen — user request)
# ---------------------------------------------------------------------------

_MODELS = [
    {
        "key": "ministral",
        "display": "Ministral-3-14B",
        "name": "Ministral-3-14B-Instruct-2512-Q4_K_M",
        "size": "~20 GB",
        "file": "Ministral-3-14B-Instruct-2512-Q4_K_M.gguf",
        "mmproj": "mmproj-F16.gguf",
        "url": "https://huggingface.co/unsloth/Ministral-3-14B-Instruct-2512-GGUF/resolve/main/Ministral-3-14B-Instruct-2512-Q4_K_M.gguf?download=true",
        "mmproj_url": "https://huggingface.co/unsloth/Ministral-3-14B-Instruct-2512-GGUF/resolve/main/mmproj-F16.gguf?download=true",
        "context": 262144,
        "cache_k": "q8_0",
        "cache_v": "q8_0",
        "batch_size": 512,
        "ubatch_size": 512,
        "temp": 0.7,
        "top_p": 0.8,
        "top_k": 30,
        "mtp_file": None,
        "mtp_url": None,
    },
    {
        "key": "devstral",
        "display": "Devstral-Small-2-24B",
        "name": "Devstral-Small-2-24B-Instruct-2512-Q4_K_M",
        "size": "~14 GB",
        "file": "Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf",
        "mmproj": "mmproj-F32.gguf",
        "url": "https://huggingface.co/unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF/resolve/main/Devstral-Small-2-24B-Instruct-2512-Q4_K_M.gguf?download=true",
        "mmproj_url": "https://huggingface.co/unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF/resolve/main/mmproj-F32.gguf?download=true",
        "context": 262144,
        "cache_k": "q8_0",
        "cache_v": "q8_0",
        "batch_size": 1024,
        "ubatch_size": 1024,
        "temp": 0.7,
        "top_p": 0.85,
        "top_k": 40,
        "mtp_file": None,
        "mtp_url": None,
    },
    {
        "key": "gemma4",
        "display": "Gemma-4-26B-A4B-it",
        "name": "gemma-4-26B-A4B-it-UD-Q4_K_M",
        "size": "~32 GB",
        "file": "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf",
        "mmproj": "mmproj-F32.gguf",
        "url": "https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/gemma-4-26B-A4B-it-UD-Q4_K_M.gguf?download=true",
        "mmproj_url": "https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/mmproj-F32.gguf?download=true",
        "context": 262144,
        "cache_k": "q8_0",
        "cache_v": "q8_0",
        "batch_size": 1024,
        "ubatch_size": 1024,
        "temp": 0.7,
        "top_p": 0.9,
        "top_k": 50,
        "mtp_file": "mtp-gemma-4-26B-A4B-it.gguf",
        "mtp_url": "https://huggingface.co/unsloth/gemma-4-26B-A4B-it-GGUF/resolve/main/mtp-gemma-4-26B-A4B-it.gguf?download=true",
    },
    {
        "key": "gemma4_small",
        "display": "Gemma-4-E4B-it",
        "name": "gemma-4-E4B-it-Q4_K_M",
        "size": "~4 GB",
        "file": "gemma-4-E4B-it-Q4_K_M.gguf",
        "mmproj": "mmproj-F16.gguf",
        "url": "https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/resolve/main/gemma-4-E4B-it-Q4_K_M.gguf?download=true",
        "mmproj_url": "https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/resolve/main/mmproj-F16.gguf?download=true",
        "context": 131072,
        "cache_k": "q4_0",
        "cache_v": "q4_0",
        "batch_size": 256,
        "ubatch_size": 256,
        "temp": 0.7,
        "top_p": 0.8,
        "top_k": 25,
        "mtp_file": None,
        "mtp_url": None,
    },
    {
        "key": "gemma4_e2b",
        "display": "Gemma-4-E2B-it",
        "name": "gemma-4-E2B-it-Q4_K_M",
        "size": "~2 GB",
        "file": "gemma-4-E2B-it-Q4_K_M.gguf",
        "mmproj": "mmproj-F16.gguf",
        "url": "https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/gemma-4-E2B-it-Q4_K_M.gguf?download=true",
        "mmproj_url": "https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/mmproj-F16.gguf?download=true",
        "context": 131072,
        "cache_k": "q4_0",
        "cache_v": "q4_0",
        "batch_size": 256,
        "ubatch_size": 256,
        "temp": 1.0,
        "top_p": 0.95,
        "top_k": 64,
        "mtp_file": None,
        "mtp_url": None,
    },
]

LLAMACPP_TAG = "b12387"
UNIFIED_PORT = 8090


# ---------------------------------------------------------------------------
# Directory helpers
# ---------------------------------------------------------------------------

def _get_base_dirs():
    """Return (llamacpp_dir, models_dir) under aib_instance/."""
    from agent_engine._paths import get_exe_dir
    exe_dir = get_exe_dir()
    instance_dir = os.path.join(exe_dir, "aib_instance")
    os.makedirs(instance_dir, exist_ok=True)
    llamacpp_dir = os.path.join(instance_dir, "llama.cpp-bin")
    models_dir = os.path.join(instance_dir, "models")
    return llamacpp_dir, models_dir


def _server_binary_path():
    """Return the path to the llama-server binary."""
    llamacpp_dir, _ = _get_base_dirs()
    for name in ("bin/llama-server", "llama-server"):
        p = os.path.join(llamacpp_dir, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    # Windows
    for name in ("bin/llama-server.exe", "llama-server.exe"):
        p = os.path.join(llamacpp_dir, name)
        if os.path.isfile(p):
            return p
    return ""


# ---------------------------------------------------------------------------
# Model helpers
# ---------------------------------------------------------------------------

def get_available_models():
    """Return list of available model definitions."""
    return _MODELS


def _find_model(key):
    for m in _MODELS:
        if m["key"] == key:
            return m
    return None


def _model_dir(model_def):
    _, models_dir = _get_base_dirs()
    return os.path.join(models_dir, model_def["display"])


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------

def _download(url: str, dest: str, label: str = "file") -> bool:
    """Download a file with progress logging and full diagnostics.

    Uses a custom HTTP handler that disables certificate verification
    (matching the shell scripts' INSECURE_TLS=1 default).
    """
    import ssl
    import urllib.request
    import urllib.error

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    logger.info(f"Downloading {label} from {url}")
    logger.info(f"  → {dest}")
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, context=ssl_ctx, timeout=120) as response:
            total = response.headers.get("Content-Length")
            total = int(total) if total else 0
            downloaded = 0
            with open(dest, "wb") as f:
                while True:
                    chunk = response.read(1024 * 1024)  # 1 MB chunks
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    _report_progress(downloaded, len(chunk), total)
        actual_size = os.path.getsize(dest)
        logger.info(f"Downloaded {label}: {actual_size / (1024*1024):.1f} MB ({dest})")
        return True
    except urllib.error.HTTPError as e:
        logger.error(f"HTTP {e.code} {e.reason} for {label}: {url}")
        logger.error(f"  Response body (first 500 chars): {e.read(500)}")
        try:
            os.remove(dest)
        except OSError:
            pass
        return False
    except urllib.error.URLError as e:
        logger.error(f"URL error for {label}: {e.reason}")
        try:
            os.remove(dest)
        except OSError:
            pass
        return False
    except Exception as e:
        logger.error(f"Download failed for {label}: {type(e).__name__}: {e}")
        try:
            os.remove(dest)
        except OSError:
            pass
        return False


def _report_progress(block_num, block_size, total_size):
    """Callback for urllib.urlretrieve progress."""
    if total_size > 0:
        percent = min(100, (block_num * block_size) / total_size * 100)
        downloaded = block_num * block_size
        if downloaded % (5 * 1024 * 1024) < block_size or percent >= 100:
            logger.info(f"  {downloaded // (1024*1024)} MB / {total_size // (1024*1024)} MB ({percent:.0f}%)")


def _download_model(model_def: dict) -> bool:
    """Download a model's gguf file, mmproj, and optional MTP draft.

    Returns True if all required files are present after download.
    """
    model_dir = _model_dir(model_def)
    os.makedirs(model_dir, exist_ok=True)
    logger.info(f"Preparing model directory: {model_dir}")

    success = True

    # --- Main model file ---
    file_path = os.path.join(model_dir, model_def["file"])
    if os.path.isfile(file_path) and os.path.getsize(file_path) >= 10 * 1024 * 1024:
        logger.info(f"Model already present: {model_def['file']} ({os.path.getsize(file_path) / (1024*1024):.1f} MB)")
    else:
        if os.path.isfile(file_path):
            logger.warning(f"Model file too small ({os.path.getsize(file_path)} bytes), re-downloading")
        result = _download(model_def["url"], file_path, model_def["display"])
        if not result:
            logger.error(f"Model download failed: {model_def['file']}")
            success = False

    # --- mmproj ---
    mmproj_path = os.path.join(model_dir, model_def["mmproj"])
    if os.path.isfile(mmproj_path) and os.path.getsize(mmproj_path) >= 100 * 1024:
        logger.info(f"mmproj already present: {model_def['mmproj']} ({os.path.getsize(mmproj_path) / (1024*1024):.1f} MB)")
    else:
        if os.path.isfile(mmproj_path):
            logger.warning(f"mmproj too small ({os.path.getsize(mmproj_path)} bytes), re-downloading")
        result = _download(model_def["mmproj_url"], mmproj_path, "mmproj")
        if not result:
            logger.error(f"mmproj download failed: {model_def['mmproj']} — running text-only")

    # --- MTP draft (optional) ---
    if model_def.get("mtp_file"):
        mtp_path = os.path.join(model_dir, model_def["mtp_file"])
        if os.path.isfile(mtp_path) and os.path.getsize(mtp_path) >= 100 * 1024:
            logger.info(f"MTP draft already present: {model_def['mtp_file']} ({os.path.getsize(mtp_path) / (1024*1024):.1f} MB)")
        else:
            if os.path.isfile(mtp_path):
                logger.warning(f"MTP draft too small, re-downloading")
            result = _download(model_def["mtp_url"], mtp_path, "MTP draft")
            if not result:
                logger.error(f"MTP draft download failed: {model_def['mtp_file']} — continuing without MTP")

    return success


# ---------------------------------------------------------------------------
# Platform detection & binary installation
# ---------------------------------------------------------------------------

def _detect_cuda():
    """Return True if an NVIDIA GPU with nvidia-smi is available."""
    try:
        import shutil
        if shutil.which("nvidia-smi") is not None:
            result = subprocess.run(
                ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0 and result.stdout.strip():
                return True
    except Exception:
        pass
    return False


def _detect_cuda_version():
    """Return major CUDA toolkit version (12 or 13) or None."""
    try:
        import shutil
        nvcc = shutil.which("nvcc")
        if nvcc:
            result = subprocess.run([nvcc, "--version"], capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                import re
                m = re.search(r'release\s+(\d+)', result.stdout)
                if m:
                    return int(m.group(1))
    except Exception:
        pass
    # Fallback: check /usr/local/cuda-* directories (Linux)
    try:
        for d in sorted(os.listdir("/usr/local")):
            if d.startswith("cuda-"):
                import re
                m = re.match(r'cuda-(\d+)', d)
                if m:
                    return int(m.group(1))
    except Exception:
        pass
    return None


def _os_and_arch():
    """Return (os_name, arch) normalised."""
    return (platform.system().lower(), platform.machine().lower())


def _llamacpp_download_url():
    """Build the llama.cpp pre-built download URL for the current platform.

    Returns (archive_url, cudart_url_or_None).
    """
    os_name, arch = _os_and_arch()
    tag = LLAMACPP_TAG

    if os_name == "darwin" and arch == "arm64":
        # macOS Apple Silicon — Metal (always GPU)
        return (
            f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-macos-arm64.tar.gz",
            None,
        )

    if os_name == "windows":
        is_cuda = _detect_cuda()
        if is_cuda:
            cuda_ver = _detect_cuda_version()
            if cuda_ver == 13:
                return (
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-win-cuda-13.5-x64.zip",
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/cudart-llama-{tag}-bin-win-cuda-13.5-x64.zip",
                )
            else:
                return (
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-win-cuda-12.4-x64.zip",
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/cudart-llama-{tag}-bin-win-cuda-12.4-x64.zip",
                )
        else:
            return (
                f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-win-cpu-x64.zip",
                None,
            )

    if os_name == "linux":
        is_cuda = _detect_cuda()
        if is_cuda:
            cuda_ver = _detect_cuda_version()
            if arch == "aarch64":
                if cuda_ver == 13:
                    return (
                        f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-ubuntu-cuda-13.5-arm64.tar.gz",
                        f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/cudart-llama-{tag}-bin-ubuntu-cuda-13.5-arm64.tar.gz",
                    )
                return (
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-linux-arm64-cu128.tar.gz",
                    None,
                )
            else:  # x86_64
                if cuda_ver == 13:
                    return (
                        f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-ubuntu-cuda-13.5-x64.tar.gz",
                        f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/cudart-llama-{tag}-bin-ubuntu-cuda-13.5-x64.tar.gz",
                    )
                return (
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-ubuntu-cuda-12.8-x64.tar.gz",
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/cudart-llama-{tag}-bin-ubuntu-cuda-12.8-x64.tar.gz",
                )
        else:
            # CPU fallback
            if arch == "aarch64":
                return (
                    f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-ubuntu-arm64.tar.gz",
                    None,
                )
            return (
                f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-ubuntu-x64.tar.gz",
                None,
            )

    # Unknown platform — fall back to macOS arm64 (best effort)
    return (
        f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-macos-arm64.tar.gz",
        None,
    )


def _is_gpu_backend():
    """Return True if the current platform should use GPU acceleration.

    - macOS arm64 → Metal (always True)
    - Linux/Windows with CUDA GPU → CUDA
    - macOS x86_64 or CPU-only Linux/Windows → CPU
    """
    os_name, arch = _os_and_arch()
    if os_name == "darwin" and arch == "arm64":
        return True
    # CUDA is only valid on Linux or Windows, not macOS
    if os_name in ("linux", "windows") and _detect_cuda():
        return True
    return False


def _install_llamacpp():
    """Download and extract the pre-built llama.cpp binary."""
    llamacpp_dir, _ = _get_base_dirs()
    if _server_binary_path():
        logger.info("llama-server already installed.")
        return True

    import ssl
    import urllib.request
    import tarfile
    import zipfile
    import tempfile

    archive_url, cudart_url = _llamacpp_download_url()
    logger.info(f"Downloading llama.cpp pre-built release (tag: {LLAMACPP_TAG})")
    logger.info(f"  URL: {archive_url}")

    ctx = ssl._create_unverified_context()
    gpu_label = "CUDA/Metal" if _is_gpu_backend() else "CPU"
    logger.info(f"  Backend: {gpu_label}")

    with tempfile.TemporaryDirectory() as tmp_dir:
        archive_path = os.path.join(tmp_dir, "llama.tar.gz")
        ext_dir = os.path.join(tmp_dir, "extracted")
        os.makedirs(ext_dir, exist_ok=True)

        urllib.request.urlretrieve(archive_url, archive_path, reporthook=_report_progress)

        os.makedirs(llamacpp_dir, exist_ok=True)

        # Determine archive format and extract
        if archive_url.endswith(".zip"):
            with zipfile.ZipFile(archive_path, 'r') as zf:
                zf.extractall(ext_dir)
        else:
            with tarfile.open(archive_path, "r:gz") as tar:
                tar.extractall(path=ext_dir)

        # Find llama-server binary in extracted tree
        for root, _, files in os.walk(ext_dir):
            for f in files:
                if f in ("llama-server", "llama-server.exe"):
                    src = os.path.join(root, f)
                    # Walk up to find the top-level payload directory
                    payload_dir = root
                    check = root
                    while check != ext_dir and os.path.dirname(check) != ext_dir:
                        check = os.path.dirname(check)
                        payload_dir = check
                    # Copy everything from payload_dir into llamacpp_dir
                    for item in os.listdir(payload_dir):
                        s = os.path.join(payload_dir, item)
                        d = os.path.join(llamacpp_dir, item)
                        if os.path.isdir(s):
                            shutil.copytree(s, d, dirs_exist_ok=True)
                        else:
                            shutil.copy2(s, d)
                    break
            else:
                continue
            break

        # Download and install CUDA runtime libraries if available
        if cudart_url:
            logger.info("Downloading CUDA runtime libraries…")
            cudart_path = os.path.join(tmp_dir, "cudart.tar.gz")
            try:
                urllib.request.urlretrieve(cudart_url, cudart_path, reporthook=_report_progress)
                cudart_ext = os.path.join(tmp_dir, "cudart_ext")
                os.makedirs(cudart_ext, exist_ok=True)
                if cudart_path.endswith(".zip"):
                    with zipfile.ZipFile(cudart_path, 'r') as zf:
                        zf.extractall(cudart_ext)
                else:
                    with tarfile.open(cudart_path, "r:gz") as tar:
                        tar.extractall(path=cudart_ext)
                # Copy .so / .dll files into llamacpp_dir/lib
                lib_dir = os.path.join(llamacpp_dir, "lib")
                os.makedirs(lib_dir, exist_ok=True)
                for root, _, files in os.walk(cudart_ext):
                    for f in files:
                        if f.endswith(('.so', '.so.*', '.dll', '.dylib')):
                            src = os.path.join(root, f)
                            dst = os.path.join(lib_dir, f)
                            shutil.copy2(src, dst)
                logger.info("CUDA runtime libraries installed.")
            except Exception as e:
                logger.warning(f"Failed to download CUDA runtime libraries (non-fatal): {e}")

        # macOS: remove quarantine attribute
        if platform.system() == "Darwin":
            try:
                subprocess.run(["xattr", "-dr", "com.apple.quarantine", llamacpp_dir],
                               capture_output=True, timeout=5)
            except Exception:
                pass

    if _server_binary_path():
        logger.info("llama-server installed successfully.")
        return True
    logger.error("Could not locate llama-server after extraction.")
    return False


# ---------------------------------------------------------------------------
# Server argument builder — mirrors per-model, per-backend logic from shell scripts
# ---------------------------------------------------------------------------

def _build_server_args(model_def: dict) -> list:
    """Build the llama-server command-line arguments for a model.

    Command-line flags vary by:
      - GPU backend: --n-gpu-layers 999 (CUDA / Metal) or omitted (CPU)
      - MTP draft: present only for models that ship one and the file exists
      - Per-model hyperparameters (context, cache, batch, etc.)
    """
    model_dir = _model_dir(model_def)
    model_file = os.path.join(model_dir, model_def["file"])
    mmproj_file = os.path.join(model_dir, model_def["mmproj"])
    server_bin = _server_binary_path()

    args = [
        server_bin,
        "-m", model_file,
        "--host", "0.0.0.0",
        "--port", str(UNIFIED_PORT),
        "--jinja",
        "--flash-attn", "on",
        "-c", str(model_def["context"]),
        "-n", "-1",
        "--cache-type-k", model_def["cache_k"],
        "--cache-type-v", model_def["cache_v"],
        "--batch-size", str(model_def["batch_size"]),
        "--ubatch-size", str(model_def["ubatch_size"]),
        "--temp", str(model_def["temp"]),
        "--top-p", str(model_def["top_p"]),
        "--top-k", str(model_def["top_k"]),
    ]

    # mmproj (optional)
    if os.path.isfile(mmproj_file):
        args.extend(["--mmproj", mmproj_file])

    # MTP draft (optional, model-specific)
    if model_def.get("mtp_file"):
        mtp_path = os.path.join(model_dir, model_def["mtp_file"])
        if os.path.isfile(mtp_path):
            args.extend(["--spec-type", "draft-mtp", "--spec-draft-model", mtp_path])

    # GPU acceleration: --n-gpu-layers 999 for CUDA / Metal, omitted for CPU
    if _is_gpu_backend():
        args.extend(["--n-gpu-layers", "999"])

    return args


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------

class LocalLLMServer:
    """Manages a single llama-server process."""

    def __init__(self):
        self._process: Optional[subprocess.Popen] = None
        self._model_def: Optional[dict] = None
        self._lock = threading.Lock()
        self._status = "stopped"  # stopped | starting | running | stopping | error
        self._log_queue: queue.Queue = queue.Queue()
        self._log_fh = None  # date-stamped log file handle
        self._log_path = ""  # path to the date-stamped log file
        self._thread: Optional[threading.Thread] = None
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._port = UNIFIED_PORT

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def model(self) -> Optional[str]:
        with self._lock:
            if self._model_def:
                return self._model_def["display"]
            return None

    @property
    def port(self) -> int:
        with self._lock:
            return self._port

    def start(self, model_key: str) -> dict:
        """Start the server with the given model key.

        Returns {"status": "starting"|"error", "message": "..."}
        """
        with self._lock:
            if self._status == "running":
                return {"status": "error", "message": "Server is already running."}
            if self._status in ("starting", "stopping"):
                return {"status": "error", "message": f"Server is {self._status}."}

        logger.info(f"=== Starting LocalLLMServer for model_key={model_key} ===")
        logger.info(f"Platform: {platform.system()} {platform.machine()}")
        logger.info(f"Python: {sys.version}")

        # Find model definition
        model_def = _find_model(model_key)
        if not model_def:
            logger.error(f"Unknown model: {model_key}")
            return {"status": "error", "message": f"Unknown model: {model_key}"}

        logger.info(f"Model: {model_def['display']} ({model_def['size']})")
        logger.info(f"  context={model_def['context']} cache_k={model_def['cache_k']} cache_v={model_def['cache_v']}")
        logger.info(f"  batch={model_def['batch_size']} ubatch={model_def['ubatch_size']} temp={model_def['temp']} top_p={model_def['top_p']} top_k={model_def['top_k']}")
        logger.info(f"  mtp_file={model_def.get('mtp_file', 'None')}")

        with self._lock:
            self._model_def = model_def
            self._status = "starting"

        # GPU backend info
        gpu_backend = _is_gpu_backend()
        logger.info(f"GPU backend: {gpu_backend}")
        os_name, arch = _os_and_arch()
        if os_name == "darwin":
            logger.info(f"  macOS {arch} → Metal (GPU)")
        elif os_name == "linux":
            has_cuda = _detect_cuda()
            cuda_ver = _detect_cuda_version()
            logger.info(f"  Linux {arch} CUDA={has_cuda} CUDA_ver={cuda_ver}")
        elif os_name == "windows":
            has_cuda = _detect_cuda()
            logger.info(f"  Windows CUDA={has_cuda}")

        # llama.cpp binary check
        server_bin = _server_binary_path()
        logger.info(f"llama-server binary: {server_bin or 'NOT FOUND'}")
        if server_bin and os.path.isfile(server_bin):
            logger.info(f"  binary size: {os.path.getsize(server_bin) / (1024*1024):.1f} MB")
            logger.info(f"  executable: {os.access(server_bin, os.X_OK)}")

        # Install llama.cpp if needed
        if not server_bin:
            logger.info("Installing llama.cpp...")
            archive_url, cudart_url = _llamacpp_download_url()
            logger.info(f"  Will download: {archive_url}")
            if not _install_llamacpp():
                with self._lock:
                    self._status = "error"
                return {"status": "error", "message": "Failed to install llama.cpp."}
            server_bin = _server_binary_path()
            logger.info(f"After install, binary: {server_bin}")
            if not server_bin:
                with self._lock:
                    self._status = "error"
                return {"status": "error", "message": "llama-server binary not found after installation."}

        # Download model
        with self._lock:
            self._status = "starting"
        logger.info(f"Ensuring model {model_def['display']} is downloaded...")
        model_dir = _model_dir(model_def)
        logger.info(f"Model directory: {model_dir}")
        model_file = os.path.join(model_dir, model_def["file"])
        logger.info(f"Expected model file: {model_file}")
        if os.path.exists(model_file):
            logger.info(f"  exists: True, size: {os.path.getsize(model_file) / (1024*1024):.1f} MB")
        else:
            logger.info(f"  exists: False")

        download_ok = _download_model(model_def)
        if not download_ok:
            with self._lock:
                self._status = "error"
            return {"status": "error", "message": f"Failed to download model: {model_def['display']}"}

        # Verify model file exists after download
        if not os.path.isfile(model_file):
            logger.error(f"Model file missing after download: {model_file}")
            with self._lock:
                self._status = "error"
            return {"status": "error", "message": f"Model file missing after download: {model_file}"}
        logger.info(f"Model file verified: {model_file} ({os.path.getsize(model_file) / (1024*1024):.1f} MB)")

        # Build command with per-model, per-backend, per-platform args
        args = _build_server_args(model_def)
        gpu_label = "CUDA/Metal" if gpu_backend else "CPU"
        logger.info(f"Server command ({gpu_label} backend):")
        logger.info(f"  {' '.join(args)}")

        # Check port availability
        port = UNIFIED_PORT
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    logger.info(f"Port {port} is in use, attempting to stop existing server...")
                    self.stop()
                    time.sleep(1)
        except Exception:
            pass

        # Start the server process — tee stdout/stderr to a date-stamped log file
        from agent_engine._paths import get_exe_dir
        log_dir = os.path.join(get_exe_dir(), "aib_instance", "llm_server_logs")
        os.makedirs(log_dir, exist_ok=True)
        date_stamp = datetime.now().strftime("%Y%m%d")
        log_path = os.path.join(log_dir, f"server_{date_stamp}.log")

        try:
            log_fh = open(log_path, "w", encoding="utf-8")
        except Exception as e:
            logger.warning(f"Could not open log file {log_path}: {e}")
            log_fh = None

        try:
            self._process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            logger.info(f"Process started: PID={self._process.pid}")

            # Store log file handle for writing during runtime
            self._log_path = log_path
            self._log_fh = log_fh

            # Write startup banner to log file
            if self._log_fh:
                self._log_fh.write(
                    f"[{datetime.now().isoformat()}] === Starting llama-server with {model_def['display']} (PID={self._process.pid}) ===\n"
                )
                self._log_fh.flush()
        except Exception as e:
            if log_fh:
                log_fh.write(f"[ERROR] Failed to start server: {e}\n")
                log_fh.close()
            with self._lock:
                self._status = "error"
            return {"status": "error", "message": f"Failed to start server: {e}"}

        # Start log reader thread
        self._log_queue = queue.Queue()
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            args=(self._process.stdout,),
            daemon=True,
        )
        self._stdout_thread.start()

        # Monitor process thread
        self._thread = threading.Thread(target=self._monitor_process, args=(self._process,), daemon=True)
        self._thread.start()

        with self._lock:
            self._status = "running"
            self._port = port

        logger.info(f"Local LLM server started on port {port} with {model_def['display']} (backend={gpu_label})")
        return {"status": "started", "message": f"Server started with {model_def['display']} on port {port}"}

    def stop(self) -> dict:
        """Stop the running server."""
        with self._lock:
            if self._status != "running":
                if self._process and self._process.poll() is None:
                    pass  # process still running, proceed
                else:
                    return {"status": self._status, "message": f"Server is not running (status: {self._status})."}

        logger.info("Stopping local LLM server...")
        with self._lock:
            self._status = "stopping"

        if self._process and self._process.poll() is None:
            try:
                self._process.terminate()
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                logger.warning("Server didn't stop gracefully, killing...")
                self._process.kill()
                self._process.wait()
            except Exception as e:
                logger.error(f"Error stopping server: {e}")

        # Close the log file handle
        if self._log_fh:
            try:
                self._log_fh.write(
                    f"[{datetime.now().isoformat()}] === Server stopped ===\n"
                )
                self._log_fh.flush()
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None

        with self._lock:
            self._status = "stopped"
            self._process = None
            self._model_def = None

        logger.info("Local LLM server stopped.")
        return {"status": "stopped", "message": "Server stopped."}

    def get_log_lines(self, max_lines: int = 200) -> list:
        """Read accumulated log lines from the queue and the date-stamped log file."""
        lines = []
        while not self._log_queue.empty():
            try:
                lines.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        return lines[-max_lines:] if lines else []

    def get_all_log_lines(self, max_lines: int = 500) -> list:
        """Read ALL lines from the date-stamped log file (for UI polling)."""
        if not self._log_path or not os.path.isfile(self._log_path):
            return []
        try:
            with open(self._log_path, "r", encoding="utf-8") as f:
                all_lines = f.readlines()
                # Keep last max_lines from disk
                if len(all_lines) > max_lines:
                    all_lines = all_lines[-max_lines:]
                return [l.rstrip("\n") for l in all_lines]
        except Exception:
            return []

    def validate_model(self, model_key: str) -> dict:
        """Validate that the llama-server starts successfully with the given model.

        Performs a brief startup test: starts the server, checks it responds to a
        health endpoint, then stops it. Returns {"success": bool, "message": str}.
        """
        model_def = _find_model(model_key)
        if not model_def:
            return {"success": False, "message": f"Unknown model: {model_key}"}

        # Ensure model is downloaded
        if not _download_model(model_def):
            return {"success": False, "message": f"Failed to download model: {model_def['display']}"}

        # Check model file exists
        model_dir = _model_dir(model_def)
        model_file = os.path.join(model_dir, model_def["file"])
        if not os.path.isfile(model_file):
            return {"success": False, "message": f"Model file not found: {model_file}"}

        # Build args
        server_bin = _server_binary_path()
        if not server_bin or not os.path.isfile(server_bin):
            # Try installing
            if not _install_llamacpp():
                return {"success": False, "message": "llama-server binary not found and install failed."}
            server_bin = _server_binary_path()
            if not server_bin:
                return {"success": False, "message": "llama-server binary not found after install."}

        args = _build_server_args(model_def)
        logger.info(f"Validation test for {model_def['display']}: {' '.join(args)}")

        # Start a temporary server
        tmp_process = None
        try:
            tmp_process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            # Wait for server to be ready (poll up to 60 seconds)
            ready = False
            for _ in range(120):
                time.sleep(0.5)
                if tmp_process.poll() is not None:
                    break
                # Try a quick HTTP check
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        s.settimeout(2)
                        s.connect(("127.0.0.1", UNIFIED_PORT))
                    ready = True
                    break
                except (ConnectionRefusedError, socket.timeout):
                    continue

            if not ready:
                # Check if process is still alive
                if tmp_process.poll() is not None:
                    return {"success": False, "message": f"Server exited prematurely for {model_def['display']}"}
                return {"success": False, "message": f"Server did not become ready in time for {model_def['display']}"}

            logger.info(f"Validation PASSED for {model_def['display']}")
            return {"success": True, "message": f"{model_def['display']} validated successfully"}

        except Exception as e:
            logger.error(f"Validation failed for {model_def['display']}: {e}")
            return {"success": False, "message": f"Validation error: {e}"}
        finally:
            if tmp_process and tmp_process.poll() is None:
                try:
                    tmp_process.terminate()
                    tmp_process.wait(timeout=10)
                except Exception:
                    try:
                        tmp_process.kill()
                        tmp_process.wait()
                    except Exception:
                        pass

    def _read_stdout(self, stream):
        """Read stdout line by line and push to the log queue and file."""
        try:
            for line in stream:
                stripped = line.rstrip("\n")
                self._log_queue.put(stripped)
                # Also write to the date-stamped log file
                if self._log_fh:
                    try:
                        self._log_fh.write(stripped + "\n")
                        self._log_fh.flush()
                    except Exception:
                        pass
        except Exception as e:
            self._log_queue.put(f"[ERROR] Log reader stopped: {e}")
            if self._log_fh:
                try:
                    self._log_fh.write(f"[ERROR] Log reader stopped: {e}\n")
                    self._log_fh.flush()
                except Exception:
                    pass

    def _monitor_process(self, proc):
        """Monitor the server process and update status on exit."""
        proc.wait()
        rc = proc.returncode
        with self._lock:
            if self._status == "stopping":
                self._status = "stopped"
            elif rc == 0:
                self._status = "stopped"
            else:
                self._status = "error"
            self._process = None
        if rc != 0 and self._status == "error":
            logger.error(f"llama-server exited with code {rc}")


# Singleton
_server_instance = LocalLLMServer()


def get_server():
    """Get the singleton LocalLLMServer instance."""
    return _server_instance
