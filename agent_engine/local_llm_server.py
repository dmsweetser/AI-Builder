"""Built-in local LLM server manager.

Launches and manages a llama.cpp llama-server process for local inference.
Replaces the external llama_server_*.sh scripts — all model metadata,
download logic, and server lifecycle are handled in Python.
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
from pathlib import Path
from typing import Optional
from agent_engine._paths import get_exe_dir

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


def _get_base_dirs():
    """Return (llamacpp_dir, models_dir) under aib_instance/."""
    exe_dir = get_exe_dir()
    instance_dir = os.path.join(exe_dir, "aib_instance")
    os.makedirs(instance_dir, exist_ok=True)
    llamacpp_dir = os.path.join(instance_dir, "llama.cpp-bin")
    models_dir = os.path.join(instance_dir, "models")
    return llamacpp_dir, models_dir


def _server_binary_path():
    """Return the path to the llama-server binary."""
    llamacpp_dir, _ = _get_base_dirs()
    # Try bin/llama-server first, then llama-server at root
    for name in ("llama-server", "bin/llama-server"):
        p = os.path.join(llamacpp_dir, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def get_available_models():
    """Return list of available model definitions."""
    return _MODELS


def _download(url: str, dest: str, label: str = "file"):
    """Download a file with progress logging."""
    import ssl
    import urllib.request

    ctx = ssl._create_unverified_context()
    logger.info(f"Downloading {label} from {url}")
    try:
        # Use a simple urllib download (no progress bar for simplicity)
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


def _install_llamacpp():
    """Download and extract the pre-built llama.cpp binary."""
    llamacpp_dir, _ = _get_base_dirs()
    if os.path.isfile(os.path.join(llamacpp_dir, "llama-server")) or \
       os.path.isfile(os.path.join(llamacpp_dir, "bin", "llama-server")):
        if _server_binary_path():
            logger.info("llama-server already installed.")
            return True

    import ssl
    import urllib.request
    import tarfile
    import tempfile

    logger.info(f"Downloading llama.cpp pre-built release (tag: {LLAMACPP_TAG})")
    archive_url = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMACPP_TAG}/llama-{LLAMACPP_TAG}-bin-macos-arm64.tar.gz"

    # Check if we're on macOS arm64
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        # Try linux cuda arm64 or linux x86_64
        if platform.system() == "Linux":
            if platform.machine() == "aarch64":
                archive_url = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMACPP_TAG}/llama-{LLAMACPP_TAG}-bin-linux-arm64-cu128.tar.gz"
            else:
                archive_url = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMACPP_TAG}/llama-{LLAMACPP_TAG}-bin-linux-x86_64-cu128.tar.gz"
        else:
            # Windows or unknown — fall back to macOS arm64 and hope for the best
            pass

    ctx = ssl._create_unverified_context()

    with tempfile.TemporaryDirectory() as tmp_dir:
        archive_path = os.path.join(tmp_dir, "llama.tar.gz")
        urllib.request.urlretrieve(archive_url, archive_path, reporthook=_report_progress)

        os.makedirs(llamacpp_dir, exist_ok=True)
        with tarfile.open(archive_path, "r:gz") as tar:
            tar.extractall(path=tmp_dir + "/extracted")

        # Find llama-server binary in extracted tree
        extracted = tmp_dir + "/extracted"
        for root, _, files in os.walk(extracted):
            for f in files:
                if f == "llama-server":
                    src = os.path.join(root, f)
                    # Find parent directory (could be bin/ or payload/)
                    payload_dir = root
                    # Walk up to find the top-level payload
                    check = root
                    while check != extracted and os.path.dirname(check) != extracted:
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

    if _server_binary_path():
        logger.info("llama-server installed successfully.")
        return True
    logger.error("Could not locate llama-server after extraction.")
    return False


def _download_model(model_def: dict):
    """Download a model's gguf file, mmproj, and optional MTP draft."""
    _, models_dir = _get_base_dirs()
    model_dir = os.path.join(models_dir, model_def["display"])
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


def _build_server_args(model_def: dict) -> list:
    """Build the llama-server command-line arguments for a model."""
    _, models_dir = _get_base_dirs()
    model_dir = os.path.join(models_dir, model_def["display"])
    model_file = os.path.join(model_dir, model_def["file"])
    mmproj_file = os.path.join(model_dir, model_def["mmproj"])

    args = [
        _server_binary_path(),
        "-m", model_file,
        "--host", "0.0.0.0",
        "--port", str(UNIFIED_PORT),
        "--n-gpu-layers", "999",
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

    if os.path.isfile(mmproj_file):
        args.extend(["--mmproj", mmproj_file])

    if model_def.get("mtp_file"):
        mtp_path = os.path.join(model_dir, model_def["mtp_file"])
        if os.path.isfile(mtp_path):
            args.extend(["--spec-type", "draft-mtp", "--spec-draft-model", mtp_path])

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
        model_def = None
        for m in _MODELS:
            if m["key"] == model_key:
                model_def = m
                break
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

        # Build command
        args = _build_server_args(model_def)

        # Check port availability
        import socket
        port = UNIFIED_PORT
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                # Port is in use — try to kill existing process
                logger.info(f"Port {port} is in use, attempting to stop existing server...")
                self.stop()
                time.sleep(1)

        # Start the server process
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

        logger.info(f"Local LLM server started on port {port} with {model_def['display']}")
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
