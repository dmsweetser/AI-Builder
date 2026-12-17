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
        "mmproj_url": "https://huggingface.co/unsloth/gemma-4-E4B-it-GGUF/resolve/main/gemma-4-E4B-it-Q4_K_M.gguf?download=true",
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
        "mmproj_url": "https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/main/gemma-4-E2B-it-Q4_K_M.gguf?download=true",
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

def _download(url: str, dest: str, label: str = "file"):
    """Download a file with progress logging."""
    import ssl
    import urllib.request

    ctx = ssl._create_unverified_context()
    logger.info(f"Downloading {label} from {url}")
    try:
        urllib.request.urlretrieve(url, dest, reporthook=_report_progress)
        logger.info(f"Downloaded {label} to {dest}")
        return True
    except Exception as e:
        logger.error(f"Download failed for {label}: {e}")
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


def _download_model(model_def: dict):
    """Download a model's gguf file, mmproj, and optional MTP draft."""
    _, models_dir = _get_base_dirs()
    model_dir = _model_dir(model_def)
    os.makedirs(model_dir, exist_ok=True)

    file_path = os.path.join(model_dir, model_def["file"])
    if not os.path.isfile(file_path) or os.path.getsize(file_path) < 10 * 1024 * 1024:
        _download(model_def["url"], file_path, model_def["display"])
    else:
        logger.info(f"Model already present: {model_def['file']}")

    mmproj_path = os.path.join(model_dir, model_def["mmproj"])
    if not os.path.isfile(mmproj_path) or os.path.getsize(mmproj_path) < 100 * 1024:
        _download(model_def["mmproj_url"], mmproj_path, "mmproj")
    else:
        logger.info(f"mmproj already present: {model_def['mmproj']}")

    # MTP draft (optional)
    if model_def.get("mtp_file"):
        mtp_path = os.path.join(model_dir, model_def["mtp_file"])
        if not os.path.isfile(mtp_path):
            _download(model_def["mtp_url"], mtp_path, "MTP draft")
        else:
            logger.info(f"MTP draft already present: {model_def['mtp_file']}")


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

        # Find model definition
        model_def = _find_model(model_key)
        if not model_def:
            return {"status": "error", "message": f"Unknown model: {model_key}"}

        with self._lock:
            self._model_def = model_def
            self._status = "starting"

        # Install llama.cpp if needed
        if not _server_binary_path():
            logger.info("Installing llama.cpp...")
            if not _install_llamacpp():
                with self._lock:
                    self._status = "error"
                return {"status": "error", "message": "Failed to install llama.cpp."}

        # Download model
        with self._lock:
            self._status = "starting"
        logger.info(f"Ensuring model {model_def['display']} is downloaded...")
        if not _download_model(model_def):
            with self._lock:
                self._status = "error"
            return {"status": "error", "message": f"Failed to download model: {model_def['display']}"}

        # Build command with per-model, per-backend, per-platform args
        args = _build_server_args(model_def)
        gpu_label = "CUDA/Metal" if _is_gpu_backend() else "CPU"
        logger.info(f"Server args (backend={gpu_label}): {' '.join(args[:3])} ...")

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

        # Start the server process
        from agent_engine._paths import get_exe_dir
        log_dir = os.path.join(get_exe_dir(), "aib_instance", "llm_server_logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "server.log")

        try:
            self._process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception as e:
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

        with self._lock:
            self._status = "stopped"
            self._process = None
            self._model_def = None

        logger.info("Local LLM server stopped.")
        return {"status": "stopped", "message": "Server stopped."}

    def get_log_lines(self, max_lines: int = 200) -> list:
        """Read accumulated log lines from the queue."""
        lines = []
        while not self._log_queue.empty():
            try:
                lines.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        return lines[-max_lines:] if lines else []

    def _read_stdout(self, stream):
        """Read stdout line by line and push to the log queue."""
        try:
            for line in stream:
                self._log_queue.put(line.rstrip("\n"))
        except Exception as e:
            self._log_queue.put(f"[ERROR] Log reader stopped: {e}")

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
