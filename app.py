import sys
import os
import json
import tempfile
from typing import Any, Dict
import uuid
import time
import subprocess
import platform
import queue
import threading
import shutil
import atexit
import signal
import re
import logging
from datetime import datetime
from flask import Flask, Response, request, jsonify, render_template, send_from_directory
import html
from typing import Any, Dict, List, Optional
from agent_engine import run as agent_run
from agent_engine import get_job_state_repo

# --- Resolve app directory (works for both dev and PyInstaller one-file builds) ---
def _get_app_dir():
    """Return the directory containing the app assets.

    For PyInstaller one-file builds, sys._MEIPASS points to the extracted
    temp directory that contains templates/ and static/ bundled by PyInstaller.
    For one-dir builds, same thing — sys._MEIPASS has the bundled assets.
    For dev, use the directory containing this file.
    """
    if hasattr(sys, '_MEIPASS'):
        return sys._MEIPASS
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

_app_dir = _get_app_dir()

from agent_engine import AgentEngine, EngineConfig, ToolResult, get_registry
from agent_engine.config import EngineConfig as Config
from agent_engine._paths import get_exe_dir

# --- Determine template/static paths ---
_templates_dir = os.path.join(_app_dir, 'templates')
_static_dir = os.path.join(_app_dir, 'static')

if not os.path.isdir(_templates_dir) or not os.path.isdir(_static_dir):
    _fallback_dir = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
    if os.path.isdir(os.path.join(_fallback_dir, 'templates')):
        _templates_dir = os.path.join(_fallback_dir, 'templates')
        _static_dir = os.path.join(_fallback_dir, 'static')
        _app_dir = _fallback_dir

app = Flask(__name__,
            template_folder=_templates_dir,
            static_folder=_static_dir)

# --- Persistent data directory ---
_AIB_INSTANCE = os.path.join(get_exe_dir(), "aib_instance")
PROJECTS_DIR = os.path.join(_AIB_INSTANCE)
os.makedirs(PROJECTS_DIR, exist_ok=True)
CHATS_DIR = os.path.join(_AIB_INSTANCE, "chats")
SETTINGS_FILE = os.path.join(_AIB_INSTANCE, "settings.json")

# --- App-wide logger ---
_APP_LOG_DIR = os.path.join(_AIB_INSTANCE, "logs")
os.makedirs(_APP_LOG_DIR, exist_ok=True)
_APP_LOG_FILE = os.path.join(_APP_LOG_DIR, "app.log")

# Create the app-wide logger (separate from per-engine loggers)
app_logger = logging.getLogger("ai_builder")
app_logger.setLevel(logging.INFO)
app_logger.handlers = []
app_logger.propagate = False

# File handler — all requests, responses, errors, significant events
_fh = logging.FileHandler(_APP_LOG_FILE)
_fh.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
app_logger.addHandler(_fh)

# Stream handler for console output
_sh = logging.StreamHandler()
_sh.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
app_logger.addHandler(_sh)

# --- Global State (Thread-Safe) ---
# Per-project concurrency guard — single engine per project.
_project_locks: Dict[str, threading.Lock] = {}  # RLock instances (broad type for compat)
_project_locks_lock = threading.Lock()

def _get_project_lock(project_id: str) -> threading.RLock:
    """Return (or create) a per-project lock for serialising engine starts.

    Uses RLock so the owning thread can release it multiple times without
    raising ``RuntimeError: release unlocked lock`` when the stop handler
    and the engine thread both attempt a release in the same finally block.
    """
    with _project_locks_lock:
        if project_id not in _project_locks:
            _project_locks[project_id] = threading.RLock()
        return _project_locks[project_id]

# Track currently running engines per project: project_id -> { engine_stop, project_config, output_dir }
_running_engines: Dict[str, Dict[str, Any]] = {}
_running_engines_lock = threading.Lock()

# Track which projects have acquired their proj_lock (for safe stop handling)
_lock_acquired_flags: Dict[str, threading.Event] = {}
_lock_flags_lock = threading.Lock()

# Track the active SSE event queue per output_dir
_sse_event_queues: Dict[str, queue.Queue] = {}
_sse_event_queues_lock = threading.Lock()

# --- Settings State ---
settings_lock = threading.RLock()
settings_cache = {}
_settings = {}


def _load_settings_unlocked():
    """Internal: load settings from disk without acquiring lock."""
    loaded = {}
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, 'r') as f:
                loaded = json.load(f)
        except Exception:
            loaded = {}

    loaded.setdefault('custom_endpoint_url', "")
    loaded.setdefault('custom_api_key', "")
    loaded.setdefault('custom_model_name', "")
    loaded.setdefault('custom_verify_ssl', False)
    loaded.setdefault('max_steps', 500)
    loaded.setdefault('timeout', 7200)
    loaded.setdefault('max_tool_result_length', 10000)
    # Context window in tokens (0 = unlimited).  Default 32768 matches
    # a typical local llama.cpp -c; the engine reserves reply space
    # (8192) + margin on top of this before trimming.  Previously 0,
    # which disabled trimming entirely in the shipped app.
    loaded.setdefault('max_context_tokens', 32768)
    loaded.setdefault('root_directory', "")
    loaded.setdefault('jd_cli_path', "")
    loaded.setdefault('java_home', "")
    loaded.setdefault('dotnet_cli_path', "")
    loaded.setdefault('shared_tools_dir', "")
    loaded.setdefault('shared_kb_path', "")

    return loaded


def load_settings():
    """Load settings from disk, falling back to defaults."""
    global settings_cache, _settings
    with settings_lock:
        if settings_cache:
            return settings_cache.copy()
        loaded = _load_settings_unlocked()
        settings_cache = loaded
        _settings = loaded
        return loaded.copy()


def save_settings(settings):
    """Save settings to disk and update cache."""
    with settings_lock:
        try:
            with open(SETTINGS_FILE, 'w') as f:
                json.dump(settings, f, indent=2)
            settings_cache.clear()
            _settings.clear()
            load_settings()
            from agent_engine.config import set_global_settings
            set_global_settings(get_settings())
            shared_dir = settings.get('shared_tools_dir', '')
            try:
                from agent_engine.tools import get_registry
                registry = get_registry()
                if shared_dir:
                    registry.set_shared_tools_dir(shared_dir)
                else:
                    registry.set_shared_tools_dir('')
            except Exception:
                pass
            # Store shared_kb_path in global settings for KB tools to read
            shared_kb = settings.get('shared_kb_path', '')
            from agent_engine.config import set_global_settings
            gs = get_settings()
            gs['shared_kb_path'] = shared_kb
            set_global_settings(gs)
        except Exception as e:
            logging.error(f"Failed to save settings: {e}")


def get_settings():
    """Get the current settings dict (thread-safe)."""
    global _settings
    with settings_lock:
        if not _settings:
            load_settings()
        return dict(_settings)


# --- Initialization ---
def init_directories():
    """Create all persistent data directories."""
    os.makedirs(_AIB_INSTANCE, exist_ok=True)
    os.makedirs(CHATS_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)

# --- Project Lock ---
_project_lock = threading.RLock()


def _save_project_unlocked(project):
    """Internal: save a project to aib_instance/<pid>/project.json (thread-safe, atomic)."""
    pid = project.get("id", "")
    if not pid:
        raise ValueError("Project must have an id")
    fpath = os.path.join(PROJECTS_DIR, pid, "project.json")
    required_fields = ["id", "name", "rootDirectory"]
    for field in required_fields:
        if field not in project:
            raise ValueError(f"Project missing required field: {field}")
    os.makedirs(os.path.dirname(fpath), exist_ok=True)
    tmp_path = fpath + ".tmp"
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(project, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, fpath)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def save_project(project):
    """Save a single project to its own JSON file (thread-safe, atomic write)."""
    with _project_lock:
        _save_project_unlocked(project)


def delete_project_file(pid):
    """Delete a project's directory (aib_instance/<pid>/)."""
    proj_dir = os.path.join(PROJECTS_DIR, pid)
    if os.path.exists(proj_dir):
        shutil.rmtree(proj_dir)
        return True
    return False

# --- Project Helpers ---
def load_projects():
    """Load all projects from per-project directories under aib_instance/<pid>/."""
    projects = []
    for pid in sorted(os.listdir(PROJECTS_DIR)):
        pid_path = os.path.join(PROJECTS_DIR, pid)
        if not os.path.isdir(pid_path):
            continue
        proj_file = os.path.join(pid_path, "project.json")
        if not os.path.exists(proj_file):
            continue
        try:
            with open(proj_file, "r", encoding="utf-8") as f:
                p = json.load(f)
            output_dir = p.get("output_dir", "")
            if output_dir:
                os.makedirs(output_dir, exist_ok=True)
            else:
                output_dir = os.path.join(_AIB_INSTANCE, pid, "output")
                p["output_dir"] = output_dir
                os.makedirs(output_dir, exist_ok=True)
            projects.append(p)
        except Exception:
            continue
    return projects


def get_project(pid):
    """Load a project by ID (thread-safe — acquires _project_lock)."""
    with _project_lock:
        projects = load_projects()
        return next((p for p in projects if p["id"] == pid), None), projects

def get_concurrent_job_info(pid):
    """Return (is_running, existing_project_id) for a project."""
    with _running_engines_lock:
        if pid in _running_engines:
            return True, pid
        return False, None

# --- Routes: Projects ---
@app.route("/favicon.ico")
@app.route("/static/favicon.ico")
def favicon():
    """Stub favicon: a 1x1 transparent GIF.

    Browsers request /favicon.ico by default even when no <link rel="icon">
    is present. Serving a real file with no-cache headers stops old clients
    from keeping a stale cached icon from a previous version of the app.
    """
    resp = send_from_directory(_static_dir, "favicon.ico",
                               mimetype="image/x-icon")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

@app.route("/")
def index():
    projects = load_projects()
    return render_template("index.html", projects=projects)

@app.route("/api/projects", methods=["GET"])
def api_get_projects():
    projects = load_projects()
    return jsonify(projects)

@app.route("/api/projects/<pid>", methods=["GET"])
def api_get_project(pid):
    project, _ = get_project(pid)
    if not project:
        return jsonify({"error": "Project not found"}), 404
    project.pop("modelConfig", None)
    return jsonify(project)

@app.route("/api/projects", methods=["POST"])
def api_create_project():
    app_logger.info(f"CREATE_PROJECT request: name={request.json.get('name', '') if request.is_json else 'N/A'}")
    with _project_lock:
        projects = load_projects()
        pid = str(uuid.uuid4())

        data = request.get_json(silent=True) or request.form.to_dict()
        name = data.get("name", "")
        if not name:
            app_logger.warning(f"CREATE_PROJECT failed: no name provided")
            return jsonify({"error": "Project name is required"}), 400

        root_directory = data.get("rootDirectory", "")
        if not root_directory:
            app_logger.warning(f"CREATE_PROJECT failed: no rootDirectory for '{name}'")
            return jsonify({"error": "Root directory is required"}), 400

        output_dir = os.path.join(_AIB_INSTANCE, pid, "output")
        os.makedirs(output_dir, exist_ok=True)

        project = {
            "id": pid,
            "name": name,
            "rootDirectory": root_directory,
            "instructions": data.get("instructions", ""),
            "isArchived": False,
            "disabled_tools": [],
            "output_dir": output_dir,
            "status": "idle",
        }

        proj_dir = os.path.join(PROJECTS_DIR, pid)
        os.makedirs(proj_dir, exist_ok=True)
        os.makedirs(os.path.join(proj_dir, "tools", "active"), exist_ok=True)
        os.makedirs(os.path.join(proj_dir, "tools", "pending"), exist_ok=True)

        projects.append(project)
        _save_project_unlocked(project)
        return jsonify(project)

@app.route("/api/projects/<pid>", methods=["POST"])
def api_update_project(pid):
    with _project_lock:
        project, projects = get_project(pid)
        if not project:
            return jsonify({"error": "Project not found"}), 404

        data = request.get_json(silent=True) or request.form.to_dict()

        root_directory = data.get("rootDirectory", project.get("rootDirectory", ""))
        if not root_directory:
            return jsonify({"error": "Root directory is required"}), 400

        instructions = data.get("instructions", project.get("instructions", ""))
        if instructions is None:
            instructions = ""
        elif not isinstance(instructions, str):
            instructions = str(instructions)

        project.update({
            "name": data.get("name", project.get("name", "")),
            "rootDirectory": root_directory,
            "instructions": instructions,
        })

        project.pop("enabled_tools", None)
        _save_project_unlocked(project)
        return jsonify({"status": "saved", "project": project})

@app.route("/api/projects/<pid>/archive", methods=["POST"])
def api_archive_project(pid):
    with _project_lock:
        projects = load_projects()
        for project in projects:
            if project["id"] == pid:
                project["isArchived"] = True
                _save_project_unlocked(project)
                break
        return jsonify({"status": "archived"})

@app.route("/api/projects/<pid>/unarchive", methods=["POST"])
def api_unarchive_project(pid):
    with _project_lock:
        projects = load_projects()
        for project in projects:
            if project["id"] == pid:
                project["isArchived"] = False
                _save_project_unlocked(project)
                break
        return jsonify({"status": "unarchived"})


@app.route("/api/projects/<pid>/run", methods=["POST"])
def api_run_project(pid):
    app_logger.info(f"RUN_PROJECT pid={pid}")
    project, projects = get_project(pid)
    if not project:
        app_logger.warning(f"RUN_PROJECT failed: project not found pid={pid}")
        return jsonify({"error": "Project not found"}), 404

    # Guard: reject if project is already running
    is_running, _ = get_concurrent_job_info(pid)
    if is_running:
        app_logger.warning(f"RUN_PROJECT failed: already running pid={pid}")
        return jsonify({"error": "Project is already running"}), 409

    output_dir = project.get("output_dir", os.path.join(_AIB_INSTANCE, pid, "output"))
    os.makedirs(output_dir, exist_ok=True)

    # Start the engine in a background thread
    t = threading.Thread(
        target=_run_engine_for_project,
        args=(project, output_dir),
        daemon=True,
    )
    t.start()
    return jsonify({
        "status": "running",
        "output_dir": output_dir,
    })


@app.route("/api/projects/<pid>/stop", methods=["POST"])
def api_stop_project(pid):
    """Stop a running project."""
    with _running_engines_lock:
        engine_info = _running_engines.get(pid)
        if engine_info:
            stop_event = engine_info.get("engine_stop")
            if stop_event:
                stop_event.set()
            del _running_engines[pid]

    # If the engine thread hasn't acquired its lock yet (race condition
    # between run and stop), force-release it so a new run can start.
    # If the engine thread has already acquired it, it will release
    # naturally in its finally block — do NOT release twice.
    proj_lock = _get_project_lock(pid)
    with _lock_flags_lock:
        flag = _lock_acquired_flags.get(pid)
    if flag is None or not flag.is_set():
        # Engine thread hasn't acquired the lock yet — it's still held
        # by this HTTP request thread's attempt (or never acquired).
        # We can't safely call release() on a Lock we don't know we hold.
        # Instead, just wait briefly for the engine thread to finish,
        # then the lock will be released naturally.
        deadline = time.monotonic() + 5.0
        while flag is None or (not flag.is_set() and time.monotonic() < deadline):
            time.sleep(0.01)
            with _lock_flags_lock:
                flag = _lock_acquired_flags.get(pid)
        # If the engine thread never started, the lock was never acquired
        # by anyone — nothing to release.
    else:
        # Engine thread acquired the lock. Wait for it to release.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            with _lock_flags_lock:
                flag = _lock_acquired_flags.get(pid)
            if flag is None:
                break
            time.sleep(0.05)

    # Update project status
    project, _ = get_project(pid)
    if project:
        project["status"] = "stopped"
        save_project(project)

    return jsonify({"status": "stopped"})


def _run_engine_for_project(project_config: Dict[str, Any], output_dir: str):
    """Run the agent engine for a project in the background."""
    pid = project_config["id"]
    app_logger.info(f"ENGINE_START pid={pid} root_dir={project_config.get('rootDirectory', '')} instructions={project_config.get('instructions', '')}...")
    proj_lock = _get_project_lock(pid)

    # Signal that this thread is about to acquire the lock
    with _lock_flags_lock:
        _lock_acquired_flags[pid] = threading.Event()

    proj_lock.acquire()

    # Mark lock as acquired
    with _lock_flags_lock:
        if pid in _lock_acquired_flags:
            _lock_acquired_flags[pid].set()

    try:
        engine_stop = threading.Event()
        terminated_event = threading.Event()
        with _running_engines_lock:
            _running_engines[pid] = {
                "engine_stop": engine_stop,
                "terminated": terminated_event,
                "project_config": project_config,
                "output_dir": output_dir,
            }

        result = run_with_agent_engine(
            project_config, output_dir=output_dir,
            stop_event=engine_stop, terminated_event=terminated_event,
        )
        app_logger.info(f"ENGINE_COMPLETE pid={pid} status={result.get('status', 'unknown')} steps={result.get('steps', 0)} summary={result.get('summary', '')}...")

        project, _ = get_project(pid)
        if project:
            project["status"] = result.get("status", "completed")
            if project["status"] == "completed":
                project["status"] = "idle"
            save_project(project)
    except Exception as e:
        logging.error(f"Engine failed for project {pid}: {e}", exc_info=True)
        app_logger.error(f"ENGINE_ERROR pid={pid} error={e}")
        project, _ = get_project(pid)
        if project:
            project["status"] = "error"
            save_project(project)
    finally:
        with _running_engines_lock:
            _running_engines.pop(pid, None)
        proj_lock.release()
        with _lock_flags_lock:
            _lock_acquired_flags.pop(pid, None)


def run_with_agent_engine(project_config: Dict[str, Any], output_dir: str = None,
                          stop_event=None, terminated_event=None,
                          skip_archive: bool = False) -> Dict[str, Any]:
    """Run the multi-step agentic engine (delegates to agent_engine).

    Args:
        skip_archive: When True, skip archiving the output directory.
            Used for continuation runs where preserving conversation history
            is critical.
    """

    if "job_id" not in project_config:
        project_config["job_id"] = str(int(time.time() * 1000))

    root_dir = project_config.get("rootDirectory", "")

    if output_dir is None:
        pid = project_config.get("id", project_config.get("job_id", ""))
        output_dir = os.path.join(root_dir, "aib_instance", pid, "output")
    if not skip_archive:
        _archive_output_dir(output_dir)

    # Write instructions to file
    instructions_file = os.path.join(output_dir, "instructions.txt")
    os.makedirs(output_dir, exist_ok=True)
    with open(instructions_file, 'w', encoding='utf-8') as f:
        f.write(project_config.get("instructions", ""))

    from agent_engine import run_with_stop_event as _agent_run_int
    return _agent_run_int(
        project_config, output_dir=output_dir, stop_event=stop_event,
        terminated_event=terminated_event,
    )


def _archive_output_dir(output_dir: str) -> None:
    """Archive the entire output directory so the next run starts clean."""
    if not os.path.isdir(output_dir):
        return

    archive_name = "archive_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_dir = os.path.join(os.path.dirname(output_dir), archive_name)

    try:
        shutil.move(output_dir, archive_dir)
    except OSError:
        try:
            shutil.copytree(output_dir, archive_dir)
            shutil.rmtree(output_dir, ignore_errors=True)
        except Exception:
            try:
                for entry in os.listdir(output_dir):
                    _path = os.path.join(output_dir, entry)
                    if os.path.isdir(_path):
                        shutil.rmtree(_path, ignore_errors=True)
                    else:
                        os.remove(_path)
            except Exception:
                pass


# --- Routes: Chat ---
@app.route("/api/chats", methods=["GET"])
def api_list_chats():
    chats = []
    if os.path.exists(CHATS_DIR):
        for fname in os.listdir(CHATS_DIR):
            if fname.endswith(".json"):
                fpath = os.path.join(CHATS_DIR, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        first_message = data.get("messages", [{}])[0] if data.get("messages") else {}
                        title = first_message.get("content", "New Chat")[:200]
                        timestamp = data.get("timestamp", data.get("id", ""))
                        chats.append({
                            "id": data.get("id", fname.replace(".json", "")),
                            "title": title,
                            "timestamp": timestamp
                        })
                except Exception:
                    continue
    chats.sort(key=lambda x: x.get("timestamp", x.get("id", "")), reverse=True)
    return jsonify(chats)

@app.route("/api/chats", methods=["POST"])
def api_create_chat():
    os.makedirs(CHATS_DIR, exist_ok=True)
    chat_id = str(uuid.uuid4())
    chat_path = os.path.join(CHATS_DIR, f"{chat_id}.json")
    timestamp = request.json.get("timestamp", datetime.now().isoformat()) if request.json else datetime.now().isoformat()
    with open(chat_path, "w", encoding="utf-8") as f:
        json.dump({"id": chat_id, "messages": [], "timestamp": timestamp}, f)
    return jsonify({"id": chat_id, "timestamp": timestamp})

@app.route("/api/chats/<chat_id>", methods=["GET"])
def api_get_chat(chat_id):
    chat_path = os.path.join(CHATS_DIR, f"{chat_id}.json")
    if not os.path.exists(chat_path):
        return jsonify({"error": "Chat not found"}), 404
    try:
        with open(chat_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/chats/<chat_id>/messages", methods=["POST"])
def api_send_message(chat_id):
    data = request.get_json(silent=True) or {}
    message = data.get("content", data.get("message", ""))
    image_data = data.get("image", "")

    if not message and not image_data:
        return jsonify({"error": "Missing message content"}), 400

    chat_path = os.path.join(CHATS_DIR, f"{chat_id}.json")
    if not os.path.exists(chat_path):
        return jsonify({"error": "Chat not found"}), 404

    try:
        with open(chat_path, "r", encoding="utf-8") as f:
            chat_data = json.load(f)

        msg_entry = {"role": "user", "content": message}
        if image_data:
            msg_entry["image"] = image_data
        chat_data["messages"].append(msg_entry)
        chat_data["timestamp"] = datetime.now().isoformat()
        with open(chat_path, "w", encoding="utf-8") as f:
            json.dump(chat_data, f, indent=2)

        messages = chat_data["messages"]
        prompt_parts = []
        for msg in messages:
            role = msg["role"]
            content = msg["content"]
            if role == "user":
                prompt_parts.append(f"User: {content}")
            else:
                prompt_parts.append(f"Assistant: {content}")

        prompt = "\n".join(prompt_parts) + "\nAssistant:"

        def generate():
            response_content = ""
            try:
                import urllib.request
                import ssl
                endpoint_url = Config.get_custom_endpoint_url()
                api_key = Config.get_custom_api_key()
                model_name = Config.get_custom_model_name()
                if not all([endpoint_url, model_name]):
                    raise ValueError("Missing custom endpoint credentials")

                openai_messages = []
                for msg in chat_data["messages"]:
                    openai_msg = {"role": msg["role"], "content": msg["content"]}
                    if msg.get("image"):
                        openai_msg["content"] = [
                            {"type": "image_url", "image_url": {"url": msg["image"]}}
                        ]
                        if msg["content"]:
                            openai_msg["content"].insert(0, {
                                "type": "text",
                                "text": msg["content"]
                            })
                    openai_messages.append(openai_msg)

                payload = {
                    "model": model_name,
                    "messages": openai_messages,
                    "stream": True,
                }
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                verify_ssl = Config.get_custom_verify_ssl()
                if verify_ssl:
                    context = ssl.create_default_context()
                else:
                    context = ssl._create_unverified_context()
                data_bytes = json.dumps(payload).encode('utf-8')
                req = urllib.request.Request(endpoint_url, data=data_bytes, headers=headers, method='POST')
                with urllib.request.urlopen(req, context=context, timeout=300) as response:
                    for line in response:
                        line = line.decode('utf-8').strip()
                        if not line.startswith('data: '):
                            continue
                        data_str = line[6:]
                        if data_str == '[DONE]':
                            break
                        try:
                            chunk = json.loads(data_str)
                            delta = chunk.get('choices', [{}])[0].get('delta', {})
                            c = delta.get('content', '')
                            if c:
                                response_content += c
                                yield c
                                if len(response_content) % 20 == 0:
                                    chat_data["messages"] = [m for m in chat_data["messages"] if m["role"] != "assistant"]
                                    chat_data["messages"].append({"role": "assistant", "content": response_content})
                                    chat_data["timestamp"] = datetime.now().isoformat()
                                    with open(chat_path, "w", encoding="utf-8") as f:
                                        json.dump(chat_data, f, indent=2)
                        except json.JSONDecodeError:
                            continue

                chat_data["messages"] = [m for m in chat_data["messages"] if m["role"] != "assistant"]
                chat_data["messages"].append({"role": "assistant", "content": response_content})
                chat_data["timestamp"] = datetime.now().isoformat()
                with open(chat_path, "w", encoding="utf-8") as f:
                    json.dump(chat_data, f, indent=2)
            except Exception as _e:
                _fallback_ok = False
                try:
                    _fallback_messages = []
                    for msg in chat_data["messages"]:
                        if msg.get("image"):
                            _img_info = " (image attached)" if msg.get("image", "").startswith("data:") else ""
                            _fallback_text = (f"{msg['content']}{_img_info}" if msg["content"]
                                              else f"[Image attached — your endpoint may not support images]")
                            _fallback_messages.append({"role": msg["role"], "content": _fallback_text})
                        else:
                            _fallback_messages.append({"role": msg["role"], "content": msg["content"]})

                    _fallback_payload = {
                        "model": model_name,
                        "messages": _fallback_messages,
                        "stream": True,
                    }
                    _fallback_data = json.dumps(_fallback_payload).encode('utf-8')
                    _fallback_req = urllib.request.Request(
                        endpoint_url, data=_fallback_data,
                        headers=headers, method='POST'
                    )
                    with urllib.request.urlopen(_fallback_req, context=context, timeout=300) as _response:
                        _fallback_content = ""
                        for _line in _response:
                            _line = _line.decode('utf-8').strip()
                            if not _line.startswith('data: '):
                                continue
                            _dstr = _line[6:]
                            if _dstr == '[DONE]':
                                break
                            try:
                                _chunk = json.loads(_dstr)
                                _delta = _chunk.get('choices', [{}])[0].get('delta', {})
                                _c = _delta.get('content', '')
                                if _c:
                                    _fallback_content += _c
                                    _prefix = "[Retried without image] " if _fallback_content == _c else ""
                                    yield _prefix + _c
                                    if len(_fallback_content) % 20 == 0:
                                        chat_data["messages"] = [m for m in chat_data["messages"] if m["role"] != "assistant"]
                                        chat_data["messages"].append({"role": "assistant", "content": _fallback_content})
                                        chat_data["timestamp"] = datetime.now().isoformat()
                                        with open(chat_path, "w", encoding="utf-8") as f:
                                            json.dump(chat_data, f, indent=2)
                            except json.JSONDecodeError:
                                continue
                        chat_data["messages"] = [m for m in chat_data["messages"] if m["role"] != "assistant"]
                        chat_data["messages"].append({"role": "assistant", "content": _fallback_content})
                        chat_data["timestamp"] = datetime.now().isoformat()
                        with open(chat_path, "w", encoding="utf-8") as f:
                            json.dump(chat_data, f, indent=2)
                        _fallback_ok = True
                except Exception:
                    pass
                if not _fallback_ok:
                    yield f"Error: {str(_e)}"

        return Response(generate(), mimetype='text/plain')
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/chats/<chat_id>", methods=["DELETE"])
def api_delete_chat(chat_id):
    chat_path = os.path.join(CHATS_DIR, f"{chat_id}.json")
    if os.path.exists(chat_path):
        os.remove(chat_path)
    return jsonify({"status": "deleted"})

@app.route("/api/chats/auto", methods=["GET"])
def api_auto_chat():
    if not os.path.exists(CHATS_DIR):
        os.makedirs(CHATS_DIR, exist_ok=True)
    chats = []
    if os.path.exists(CHATS_DIR):
        for fname in os.listdir(CHATS_DIR):
            if fname.endswith(".json"):
                chats.append(fname.replace(".json", ""))
    if not chats:
        chat_id = str(uuid.uuid4())
        chat_path = os.path.join(CHATS_DIR, f"{chat_id}.json")
        with open(chat_path, "w", encoding="utf-8") as f:
            json.dump({"id": chat_id, "messages": [], "timestamp": datetime.now().isoformat()}, f)
        return jsonify({"created": True, "id": chat_id})
    return jsonify({"created": False, "id": chats[-1]})


# --- Settings Routes ---
@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    settings = load_settings()
    return jsonify(settings)

@app.route("/api/settings", methods=["POST"])
def api_save_settings():
    data = request.json
    if not data:
        return jsonify({"error": "No settings data provided"}), 400
    app_logger.info(f"SETTINGS_SAVE keys={list(data.keys())}")

    current = load_settings()
    for key, value in data.items():
        current[key] = value

    save_settings(current)
    return jsonify({"status": "saved"})


# --- Agent Routes ---

def _run_engine_in_background(project_config, output_dir, step_callback=None, stop_event=None,
                               prev_step_history=None, continue_from_job=None, project_id=None,
                               terminated_event=None):
    """Run the engine in a background thread. Used by tool approval resume."""
    from agent_engine import AgentEngine, run_with_stop_event

    _pid = project_id or project_config.get("id")
    proj_lock = _get_project_lock(_pid) if _pid else None
    if proj_lock:
        proj_lock.acquire()

    try:
        engine = AgentEngine(project_config, output_dir=output_dir,
                             step_callback=step_callback, stop_event=stop_event,
                             terminated=terminated_event)
        engine.reload_approved_tools()

        if prev_step_history:
            engine.step_history = prev_step_history
            engine.step_count = len(prev_step_history)
            reconstructed_messages = [engine.messages[0]]
            all_tool_names = engine.tools.tool_names()

            # Collect llm_call responses indexed by step number for lookup.
            llm_responses = {}
            for h in prev_step_history:
                if h.get("tool") == "llm_call":
                    llm_responses[h.get("step", 0)] = h.get("result", {}).get("content", "")

            tool_steps = [h for h in prev_step_history if h.get("tool") in all_tool_names]
            for idx, h in enumerate(tool_steps):
                res = h.get("result", {})
                content = res.get("content", "")
                error = res.get("error", "")
                summary = res.get("summary", "")
                if error:
                    result_display = f"Error: {error}"
                elif summary:
                    result_display = summary
                    if content:
                        result_display += f"\n\nOutput:\n{content}\n"
                elif content:
                    result_display = content
                else:
                    result_display = "(no output)"
                tool_name = h.get("tool", "unknown")
                # Maintain role alternation: after system, first msg must be
                # user.  Between tool results, insert the assistant's response
                # (from the llm_call step) so we get user→assistant→user, not
                # user→user→user.
                if idx > 0:
                    # Each tool step has a corresponding llm_call with the
                    # same step number.  Look it up.
                    step_num = h.get("step", 0)
                    llm_response = llm_responses.get(step_num, "")
                    if llm_response:
                        reconstructed_messages.append({
                            "role": "assistant",
                            "content": llm_response,
                        })
                reconstructed_messages.append({
                    "role": "user",
                    "content": f"[TOOL RESULT for {tool_name}]\n{result_display}\n[END TOOL RESULT]\n\nNow continue with your next action."
                })
            # Ensure the last message before the continuation is 'user' (it is,
            # since we always append tool results as user). If there were no
            # tool steps, we need an initial user prompt.
            last_role = reconstructed_messages[-1]["role"] if reconstructed_messages else "system"
            if last_role != "user":
                reconstructed_messages.append({
                    "role": "user",
                    "content": (
                        f"TASK INSTRUCTIONS:\n{project_config.get('instructions', '')}\n\n"
                        "Review what was already done, then take "
                        "the next appropriate action."
                    ),
                })
            reconstructed_messages.append({
                "role": "user",
                "content": (
                    f"[CONTINUATION] Your previous run completed. "
                    f"The user has new instructions for you. "
                    f"Please continue working on the project with these new instructions:\n\n"
                    f"{project_config.get('instructions', '')}\n\n"
                    f"Review what was already done, then take the next appropriate action.\n\n"
                    f"TOOL FORMAT REMINDER\n"
                    f"=====================\n\n"
                    f"Your ENTIRE response must be EXACTLY ONE JSON object:\n\n"
                    f"  {{\n"
                    f"  {{\n"
                    f'    "tool": "<tool_name>",\n'
                    f'    "<param_key>": "<param_value>",\n'
                    f'    "rationale": "optional explanation"\n'
                    f"  }}\n\n"
                    f"  • Do NOT write any other text.\n"
                    f"  • Do NOT explain what you will do — just act.\n"
                    f"  • Make EXACTLY ONE tool call per response.\n"
                    f"  • If you include more than one JSON object, only the FIRST one will be executed."
                )
            })
            engine.messages = reconstructed_messages

        result = engine.run()
    except Exception:
        raise
    finally:
        if 'engine' in dir():
            engine.close()
        if proj_lock:
            proj_lock.release()

    return {"result": result, "engine": engine}


@app.route("/api/agent/inject", methods=["POST"])
def api_agent_inject():
    data = request.json
    project_id = data.get("project_id")
    instruction = data.get("instruction", "")
    app_logger.info(f"INJECT pid={project_id} instruction={instruction}...")

    if not project_id or not instruction:
        return jsonify({"error": "project_id and instruction required"}), 400

    project, projects = get_project(project_id)
    if not project:
        return jsonify({"error": "Project not found"}), 404

    output_dir = project.get("output_dir", os.path.join(_AIB_INSTANCE, project_id, "output"))
    os.makedirs(output_dir, exist_ok=True)

    # Build a project config for the engine
    project_config = {
        "id": project["id"],
        "name": project.get("name", ""),
        "rootDirectory": project.get("rootDirectory", ""),
        "instructions": project.get("instructions", ""),
        "job_id": project.get("last_job_id", str(int(time.time() * 1000))),
        "disabled_tools": project.get("disabled_tools", []),
    }

    # Check if project is currently running
    with _running_engines_lock:
        is_running = project_id in _running_engines

    if is_running:
        # Project is running — interrupt it and start a continuation
        # Use the shared terminated event stored in _running_engines so
        # the old engine can be interrupted immediately (even while blocked
        # in the LLM client's HTTP request phase).
        with _running_engines_lock:
            engine_info = _running_engines.get(project_id)
            if engine_info:
                stop_event = engine_info.get("engine_stop")
                terminated = engine_info.get("terminated")
                if stop_event:
                    stop_event.set()
                if terminated:
                    terminated.set()

        # Release the project lock so the new engine can start.
        # Use RLock semantics: only release if we know the lock hasn't been
        # acquired by the engine thread yet (it will release naturally).
        proj_lock = _get_project_lock(project_id)
        with _lock_flags_lock:
            flag = _lock_acquired_flags.get(project_id)
        if flag is None or not flag.is_set():
            # Engine thread hasn't acquired the lock yet. Wait for it to
            # finish (or for it to never start), then the lock releases.
            deadline = time.monotonic() + 5.0
            while flag is None or (not flag.is_set() and time.monotonic() < deadline):
                time.sleep(0.01)
                with _lock_flags_lock:
                    flag = _lock_acquired_flags.get(project_id)
        else:
            # Engine thread acquired the lock. Wait for it to release.
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                with _lock_flags_lock:
                    flag = _lock_acquired_flags.get(project_id)
                if flag is None:
                    break
                time.sleep(0.05)

        # Serialize inject threads per project.
        # The lock is acquired here to block concurrent injections, then
        # immediately released — the _continue_engine thread acquires its
        # own copy of the same RLock to serialize the actual engine run.
        inject_lock = proj_lock
        inject_lock.acquire()
        inject_lock.release()

        # Clear the terminated event so future injects can still interrupt.
        with _running_engines_lock:
            ei = _running_engines.get(project_id)
            if ei and ei.get("terminated"):
                ei["terminated"].clear()

        def _continue_engine():
            engine_stop = threading.Event()
            # Share the terminated event so this engine can be interrupted
            # by future injects (the handler cleared it before starting).
            terminated = threading.Event()
            try:
                # Acquire the project lock so only one engine runs per project.
                proj_lock.acquire()
                os.makedirs(output_dir, exist_ok=True)

                cont_config = dict(project_config)
                cont_config["instructions"] = instruction
                cont_config["output_dir"] = output_dir

                from agent_engine import AgentEngine
                engine = AgentEngine(cont_config, output_dir=output_dir,
                                     stop_event=engine_stop, terminated=terminated)

                # --- Preserve existing conversation history ---
                # Read step history from the existing steps.jsonl so we
                # reconstruct the real conversation instead of starting
                # fresh.
                step_log = os.path.join(output_dir, "steps.jsonl")
                existing_steps = []
                if os.path.exists(step_log):
                    try:
                        with open(step_log, 'r', encoding='utf-8') as fh:
                            for line in fh:
                                line = line.strip()
                                if line:
                                    try:
                                        existing_steps.append(json.loads(line))
                                    except json.JSONDecodeError:
                                        pass
                    except Exception:
                        pass

                # Rebuild conversation from existing steps.
                # Start with the system prompt, then walk each step:
                #   initial user prompt (if no prior tool steps)
                #   LLM response (assistant) -> tool result (user)
                # We must maintain strict role alternation: system → user →
                # assistant → user → assistant → user ...
                reconstructed_messages = [engine.messages[0]]  # system prompt
                step_count = len(existing_steps)

                all_tool_names = engine.tools.tool_names()
                for idx, h in enumerate(existing_steps):
                    step_num = h.get("step", 0)
                    step_tool = h.get("tool", "")
                    step_result = h.get("result", {})
                    step_params = h.get("params", {})
                    step_rationale = h.get("rationale", "")
                    step_content = step_result.get("content", "") if isinstance(step_result, dict) else ""
                    step_error = step_result.get("error", "") if isinstance(step_result, dict) else ""

                    if step_tool == "llm_call":
                        # LLM call step — the response is persisted in the
                        # step's result.content (written after the LLM call).
                        llm_response = step_content
                        if llm_response:
                            # Ensure role alternation: after system, first msg
                            # must be user.  If no prior tool steps, inject the
                            # initial user prompt that triggered this LLM call.
                            has_prior_tool_steps = any(
                                eh.get("tool") in all_tool_names
                                for eh in existing_steps[:idx]
                            )
                            if not has_prior_tool_steps:
                                reconstructed_messages.append({
                                    "role": "user",
                                    "content": (
                                        f"TASK INSTRUCTIONS:\n{instruction}\n\n"
                                        "Review what was already done, then take "
                                        "the next appropriate action."
                                    ),
                                })
                            reconstructed_messages.append({
                                "role": "assistant",
                                "content": llm_response,
                            })
                        continue

                    if step_tool in all_tool_names:
                        # Regular tool call — feed the result back as user message
                        if step_error:
                            result_display = f"Error: {step_error}"
                        elif step_content:
                            result_display = step_content
                            if step_rationale:
                                result_display = f"{step_rationale}\n\n{step_content}"
                        else:
                            result_display = "(no output)"

                        reconstructed_messages.append({
                            "role": "user",
                            "content": f"[TOOL RESULT for {step_tool}]\n{result_display}\n[END TOOL RESULT]\n\nNow continue with your next action.",
                        })

                engine.step_history = existing_steps
                engine.step_count = step_count

                continuation_msg = (
                    f"[CONTINUATION] Your previous run was interrupted. "
                    f"The user has new instructions for you. "
                    f"Please continue working on the project with these new instructions:\n\n"
                    f"{instruction}\n\n"
                    f"Review what was already done, then take the next appropriate action.\n\n"
                    f"TOOL FORMAT REMINDER\n"
                    f"=====================\n\n"
                    f"Your ENTIRE response must be EXACTLY ONE JSON object:\n\n"
                    f"  {{\n"
                    f"  {{\n"
                    f'    "tool": "<tool_name>",\n'
                    f'    "<param_key>": "<param_value>",\n'
                    f'    "rationale": "optional explanation"\n'
                    f"  }}\n\n"
                    f"  • Make EXACTLY ONE tool call per response.\n"
                    f"  • If you include more than one JSON object, only the FIRST one will be executed."
                )
                reconstructed_messages.append({
                    "role": "user",
                    "content": continuation_msg
                })
                engine.messages = reconstructed_messages

                # --- Register this engine in _running_engines so the UI
                #     sees it as "running" instead of "stopped". ---
                with _running_engines_lock:
                    _running_engines[project_id] = {
                        "engine_stop": engine_stop,
                        "terminated": terminated,
                        "project_config": cont_config,
                        "output_dir": output_dir,
                    }

                try:
                    result = engine.run()
                finally:
                    engine.close()

                # Update project status after continuation completes
                project, _ = get_project(project_id)
                if project:
                    project["status"] = result.get("status", "completed")
                    if project["status"] == "completed":
                        project["status"] = "idle"
                    save_project(project)

                logging.info(f"Engine continuation completed: {result.get('status', 'unknown')}")
                app_logger.info(f"ENGINE_CONTINUATION_COMPLETE project_id={project_id} status={result.get('status', 'unknown')}")
            except Exception as e:
                logging.error(f"Engine continuation failed: {e}", exc_info=True)
                app_logger.error(f"ENGINE_CONTINUATION_ERROR project_id={project_id} error={e}")
            finally:
                with _running_engines_lock:
                    _running_engines.pop(project_id, None)
                proj_lock.release()

        continue_thread = threading.Thread(target=_continue_engine, daemon=True)
        continue_thread.start()

        return jsonify({"status": "injected", "continuation": True, "interrupted": True})

    # Project is idle — resume from existing step history (do NOT archive).
    # Archiving destroys the previous run's conversation context, forcing the
    # agent to start over.  Instead we continue where the prior run left off
    # by reconstructing the conversation from steps.jsonl.
    cont_config = dict(project_config)
    cont_config["instructions"] = instruction
    cont_config["output_dir"] = output_dir

    proj_lock = _get_project_lock(project_id)

    engine_stop = threading.Event()
    terminated = threading.Event()
    with _running_engines_lock:
        _running_engines[project_id] = {
            "engine_stop": engine_stop,
            "terminated": terminated,
            "project_config": cont_config,
            "output_dir": output_dir,
        }

    def _resume_engine():
        # Acquire the lock in THIS thread (not the HTTP thread) so that
        # the same thread that acquires also releases it — RLock ownership
        # is thread-specific in Python.
        proj_lock.acquire()
        try:
            from agent_engine import AgentEngine
            engine = AgentEngine(cont_config, output_dir=output_dir,
                                 stop_event=engine_stop, terminated=terminated)

            # --- Preserve existing conversation history ---
            # Read step history from the existing steps.jsonl so we
            # reconstruct the real conversation instead of starting
            # fresh.
            step_log = os.path.join(output_dir, "steps.jsonl")
            existing_steps = []
            if os.path.exists(step_log):
                try:
                    with open(step_log, 'r', encoding='utf-8') as fh:
                        for line in fh:
                            line = line.strip()
                            if line:
                                try:
                                    existing_steps.append(json.loads(line))
                                except json.JSONDecodeError:
                                    pass
                except Exception:
                    pass

            # Rebuild conversation from existing steps.
            # Start with the system prompt, then walk each step:
            #   initial user prompt (if no prior tool steps)
            #   LLM response (assistant) -> tool result (user)
            # We must maintain strict role alternation: system → user →
            # assistant → user → assistant → user ...
            reconstructed_messages = [engine.messages[0]]  # system prompt
            step_count = len(existing_steps)

            all_tool_names = engine.tools.tool_names()
            for idx, h in enumerate(existing_steps):
                step_num = h.get("step", 0)
                step_tool = h.get("tool", "")
                step_result = h.get("result", {})
                step_params = h.get("params", {})
                step_rationale = h.get("rationale", "")
                step_content = step_result.get("content", "") if isinstance(step_result, dict) else ""
                step_error = step_result.get("error", "") if isinstance(step_result, dict) else ""

                if step_tool == "llm_call":
                    # LLM call step — the response is now persisted in the
                    # step's result.content (written after the LLM call).
                    llm_response = step_content
                    if llm_response:
                        # Ensure role alternation: after system, first msg
                        # must be user.  If no prior tool steps, inject the
                        # initial user prompt that triggered this LLM call.
                        has_prior_tool_steps = any(
                            eh.get("tool") in all_tool_names
                            for eh in existing_steps[:idx]
                        )
                        if not has_prior_tool_steps:
                            reconstructed_messages.append({
                                "role": "user",
                                "content": (
                                    f"TASK INSTRUCTIONS:\n{instruction}\n\n"
                                    "Review what was already done, then take "
                                    "the next appropriate action."
                                ),
                            })
                        reconstructed_messages.append({
                            "role": "assistant",
                            "content": llm_response,
                        })
                    continue

                if step_tool in all_tool_names:
                    # Regular tool call — feed the result back as user message
                    if step_error:
                        result_display = f"Error: {step_error}"
                    elif step_content:
                        result_display = step_content
                        if step_rationale:
                            result_display = f"{step_rationale}\n\n{step_content}"
                    else:
                        result_display = "(no output)"

                    reconstructed_messages.append({
                        "role": "user",
                        "content": f"[TOOL RESULT for {step_tool}]\n{result_display}\n[END TOOL RESULT]\n\nNow continue with your next action.",
                    })

            engine.step_history = existing_steps
            engine.step_count = step_count

            continuation_msg = (
                    f"[CONTINUATION] Your previous run was interrupted. "
                    f"The user has new instructions for you. "
                    f"Please continue working on the project with these new instructions:\n\n"
                    f"{instruction}\n\n"
                    f"Review what was already done, then take the next appropriate action.\n\n"
                    f"TOOL FORMAT REMINDER\n"
                    f"=====================\n\n"
                    f"Your ENTIRE response must be EXACTLY ONE JSON object:\n\n"
                    f"  {{\n"
                    f'    "tool": "<tool_name>",\n'
                    f'    "params": {{\n'
                    f"  {{\n"
                    f'    "tool": "<tool_name>",\n'
                    f'    "<param_key>": "<param_value>",\n'
                    f'    "rationale": "optional explanation"\n'
                    f"  }}\n\n"
                )
            reconstructed_messages.append({
                "role": "user",
                "content": continuation_msg
            })
            engine.messages = reconstructed_messages

            try:
                result = engine.run()
            finally:
                engine.close()

            # Update project status after continuation completes
            project, _ = get_project(project_id)
            if project:
                project["status"] = result.get("status", "completed")
                if project["status"] == "completed":
                    project["status"] = "idle"
                save_project(project)

            logging.info(f"Engine continuation completed: {result.get('status', 'unknown')}")
            app_logger.info(f"ENGINE_RESUME_COMPLETE project_id={project_id} status={result.get('status', 'unknown')}")
        except Exception as e:
            logging.error(f"Engine continuation failed: {e}", exc_info=True)
            app_logger.error(f"ENGINE_RESUME_ERROR project_id={project_id} error={e}")
        finally:
            with _running_engines_lock:
                _running_engines.pop(project_id, None)
            proj_lock.release()

    resume_thread = threading.Thread(target=_resume_engine, daemon=True)
    resume_thread.start()

    return jsonify({"status": "injected", "continuation": True})




# --- Routes: Per-Project Tool Enable/Disable ---
@app.route("/api/projects/<pid>/tools", methods=["GET"])
def api_get_project_tools(pid):
    """Get per-project disabled tools list and available tools."""
    project, projects = get_project(pid)
    if not project:
        return jsonify({"error": "Project not found"}), 404
    disabled_tools = project.get("disabled_tools", [])
    output_dir = project.get("output_dir", "")
    custom_tools = []
    if output_dir:
        try:
            loader = get_registry()._get_or_create_loader(output_dir)
            custom_tools = sorted(loader.get_tool_names())
        except Exception:
            pass
    return jsonify({
        "disabled_tools": disabled_tools,
        "custom_tools": custom_tools,
    })

@app.route("/api/projects/<pid>/tools", methods=["POST"])
def api_set_project_tools(pid):
    """Set per-project disabled tools list."""
    with _project_lock:
        project, projects = get_project(pid)
        if not project:
            return jsonify({"error": "Project not found"}), 404
        data = request.get_json(silent=True) or {}
        disabled_tools = data.get("disabled_tools", [])
        project["disabled_tools"] = disabled_tools
        project.pop("enabled_tools", None)
        _save_project_unlocked(project)
        return jsonify({"status": "updated", "disabled_tools": disabled_tools})


# --- Routes: Pending Tools ---
@app.route("/api/tools/pending", methods=["GET", "POST"])
def api_get_pending_tools():
    """List all pending tool proposals awaiting user review (per-project)."""
    data = request.get_json(silent=True) or {}
    project_output_dir = data.get("project_output_dir", "")
    if not project_output_dir:
        project_output_dir = request.args.get("project_output_dir", "")
    if not project_output_dir:
        return jsonify({"error": "project_output_dir required"}), 400

    registry = get_registry()
    pending = registry.get_project_pending_tools(project_output_dir)
    return jsonify(pending)


@app.route("/api/tools/pending/<tool_name>/approve", methods=["POST"])
def api_approve_tool(tool_name):
    """Approve a pending tool proposal — moves it to active."""
    data = request.get_json(silent=True) or {}
    project_output_dir = data.get("project_output_dir", "")
    if not project_output_dir:
        project_output_dir = request.args.get("project_output_dir", "")
    if not project_output_dir:
        return jsonify({"error": "project_output_dir required"}), 400

    registry = get_registry()
    result = registry.approve_project_tool(project_output_dir, tool_name)
    if result["status"] == "approved":
        resume_file = os.path.join(project_output_dir, "_tool_approved_resume.txt")
        try:
            with open(resume_file, 'w') as f:
                f.write(tool_name)
        except Exception as e:
            logging.warning(f"Failed to write resume signal for tool {tool_name}: {e}")

        _find_project_and_resume_engine(project_output_dir, tool_name)

        return jsonify(result)
    return jsonify(result), 404


def _find_project_and_resume_engine(project_output_dir, tool_name):
    """Find the project config for an output directory and re-invoke the engine."""
    projects = load_projects()
    project_config = None
    for p in projects:
        if p.get("output_dir") == project_output_dir:
            project_config = {
                "rootDirectory": p.get("rootDirectory", ""),
                "instructions": p.get("instructions", ""),
                "job_id": p.get("last_job_id", str(int(time.time() * 1000))),
                "disabled_tools": p.get("disabled_tools", []),
            }
            break

    if not project_config:
        logging.warning(f"No project found for output_dir {project_output_dir}")
        return

    # Get the terminated_event from the running engine so the resumed engine
    # can be interrupted if the user injects new instructions.
    terminated_event = None
    with _running_engines_lock:
        ei = _running_engines.get(project_config.get("id"))
        if ei:
            terminated_event = ei.get("terminated")

    def resume_callback(event):
        pass

    def resume_engine():
        try:
            logging.info(f"Re-invoking engine for tool approval: {tool_name} in {project_output_dir}")
            _run_engine_in_background(
                project_config=project_config,
                output_dir=project_output_dir,
                step_callback=resume_callback,
                stop_event=None,
                project_id=project_config.get("id"),
                terminated_event=terminated_event,
            )
            logging.info(f"Engine resumed successfully after tool approval: {tool_name}")
        except Exception as e:
            logging.error(f"Failed to resume engine after tool approval: {e}", exc_info=True)

    resume_thread = threading.Thread(target=resume_engine, daemon=True)
    resume_thread.start()


@app.route("/api/tools/pending/<tool_name>/reject", methods=["POST"])
def api_reject_tool(tool_name):
    """Reject a pending tool proposal — removes it."""
    data = request.get_json(silent=True) or {}
    project_output_dir = data.get("project_output_dir", "")
    if not project_output_dir:
        project_output_dir = request.args.get("project_output_dir", "")
    if not project_output_dir:
        return jsonify({"error": "project_output_dir required"}), 400

    registry = get_registry()
    result = registry.reject_project_tool(project_output_dir, tool_name)
    if result["status"] == "rejected":
        return jsonify(result)
    return jsonify(result), 404


@app.route("/api/tools/approved", methods=["GET", "POST"])
def api_get_approved_tools():
    """List all approved (registered) project-local tools (per-project)."""
    data = request.get_json(silent=True) or {}
    project_output_dir = data.get("project_output_dir", "")
    if not project_output_dir:
        project_output_dir = request.args.get("project_output_dir", "")
    if not project_output_dir:
        return jsonify({"error": "project_output_dir required"}), 400

    registry = get_registry()
    loader = registry._get_or_create_loader(project_output_dir)
    tools = loader.list_tools()
    return jsonify(tools)


@app.route("/api/tools/approved/<tool_name>", methods=["DELETE"])
def api_delete_approved_tool(tool_name):
    """Delete an approved project-local tool."""
    data = request.get_json(silent=True) or {}
    project_output_dir = data.get("project_output_dir", "")
    if not project_output_dir:
        project_output_dir = request.args.get("project_output_dir", "")
    if not project_output_dir:
        return jsonify({"error": "project_output_dir required"}), 400

    registry = get_registry()
    result = registry.delete_project_tool(project_output_dir, tool_name)
    return jsonify(result)


# --- Routes: Global Tool Enable/Disable ---
@app.route("/api/tools/enable/<tool_name>", methods=["POST"])
def api_set_tool_enabled(tool_name):
    """Enable or disable a built-in tool globally."""
    data = request.json or {}
    enabled = data.get("enabled", True)
    registry = get_registry()
    result = registry.set_tool_enabled(tool_name, enabled)
    return jsonify(result)


@app.route("/api/tools/status", methods=["GET"])
def api_get_tool_status():
    """Return the enabled/disabled status of all known tools."""
    registry = get_registry()
    return jsonify(registry.get_tool_status())


@app.route("/api/tools/definitions", methods=["GET"])
def api_get_tool_definitions():
    """Return full definitions (name, description, parameters) for all known tools."""
    registry = get_registry()
    defs = registry.list_tools()
    result = {}
    for d in defs:
        result[d["name"]] = {
            "description": d.get("description", ""),
            "parameters": d.get("parameters", {}),
        }
    return jsonify(result)


# --- Routes: Knowledge Base ---

def _parse_frontmatter(text: str) -> tuple:
    """Parse YAML-like frontmatter from a Markdown string.

    Returns (frontmatter_dict, body_string).
    """
    body = text
    fm = {}
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            body = parts[2].strip()
            for line in parts[1].strip().split("\n"):
                line = line.strip()
                if ":" in line:
                    key, _, val = line.partition(":")
                    key = key.strip()
                    val = val.strip()
                    if val.startswith("[") and val.endswith("]"):
                        val = [
                            x.strip().strip('"').strip("'")
                            for x in val[1:-1].split(",")
                            if x.strip()
                        ]
                    else:
                        val = val.strip('"').strip("'")
                    fm[key] = val
    return fm, body

_KB_EXPORTS_DIR = None

def _get_kb_exports_dir():
    global _KB_EXPORTS_DIR
    if _KB_EXPORTS_DIR is None:
        from agent_engine._paths import get_kb_exports_dir
        _KB_EXPORTS_DIR = get_kb_exports_dir()
    return _KB_EXPORTS_DIR

@app.route("/api/kb/domains", methods=["GET"])
def api_kb_domains():
    """List all KB domains from the instance-level KB."""
    try:
        domains = []

        from agent_engine.tools.kb_tool import _get_kb_base_path
        instance_kb_base = _get_kb_base_path()
        if os.path.isdir(instance_kb_base):
            for d in os.listdir(instance_kb_base):
                dpath = os.path.join(instance_kb_base, d)
                if os.path.isdir(dpath):
                    # Check for parent_domain metadata
                    meta_path = os.path.join(dpath, "_domain_meta.json")
                    parent_domain = "none"
                    if os.path.isfile(meta_path):
                        try:
                            with open(meta_path, "r") as mf:
                                meta = json.load(mf)
                                parent_domain = meta.get("parent_domain", "none")
                        except Exception:
                            pass
                    domains.append({
                        "domain": d,
                        "project_id": "instance",
                        "project_name": "Instance KB",
                        "root_dir": instance_kb_base,
                        "entry_count": len([f for f in os.listdir(dpath) if f.endswith(".md") and not f.startswith("_")]),
                        "has_map": os.path.isfile(os.path.join(dpath, "_map.md")),
                        "parent_domain": parent_domain,
                    })
        return jsonify(domains)
    except Exception as e:
        app_logger.exception(f"KB domains error: {e}")
        return jsonify([])

@app.route("/api/kb/entries", methods=["GET", "POST"])
def api_kb_entries():
    """Get all entries for a domain."""
    try:
        data = request.get_json(silent=True) or (request.args.to_dict() if request.method == "GET" else {})
        domain = data.get("domain", "")
        project_id = data.get("project_id", "")
        include_raw = data.get("include_raw", "false")
        if isinstance(include_raw, bool):
            include_raw = include_raw
        else:
            include_raw = str(include_raw).lower() == "true"
        show_archived = data.get("show_archived", "false")
        if isinstance(show_archived, bool):
            show_archived = show_archived
        else:
            show_archived = str(show_archived).lower() == "true"
        if not domain or not project_id:
            return jsonify({"error": "domain and project_id required"}), 400

        # Instance-level KB only
        from agent_engine.tools.kb_tool import _get_kb_base_path
        kb_base = _get_kb_base_path()
        d = os.path.join(kb_base, domain)

        # Read domain metadata (parent_domain)
        parent_domain = "none"
        meta_path = os.path.join(d, "_domain_meta.json")
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r") as mf:
                    meta = json.load(mf)
                    parent_domain = meta.get("parent_domain", "none")
            except Exception:
                pass

        if not os.path.isdir(d):
            return jsonify({"entries": [], "map": None, "parent_domain": parent_domain})

        # Read map
        map_entry = None
        map_path = os.path.join(d, "_map.md")
        if os.path.isfile(map_path):
            try:
                with open(map_path, "r", encoding="utf-8") as f:
                    map_text = f.read()
                fm, body = _parse_frontmatter(map_text)
                map_entry = {"title": fm.get("title", "Mental Map"), "content": body}
            except Exception:
                pass

        entries = []
        for fname in sorted(os.listdir(d)):
            if not fname.endswith(".md") or fname.startswith("_"):
                continue
            # Skip archived entries unless show_archived
            if fname.startswith("archived_") and not show_archived:
                continue
            fpath = os.path.join(d, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    text = f.read()
                fm, body = _parse_frontmatter(text)
                entry = {
                    "filename": fname,
                    "title": fm.get("title", fname),
                    "type": fm.get("type", "fact"),
                    "tags": fm.get("tags", []),
                    "created": fm.get("created", ""),
                    "updated": fm.get("updated", ""),
                    "content": body,
                    "status": "archived" if fname.startswith("archived_") else "active",
                }
                if include_raw:
                    entry["raw"] = text
                entries.append(entry)
            except Exception:
                app_logger.exception(f"Failed to read KB entry: {fpath}")
                continue

        return jsonify({"map": map_entry, "entries": entries, "parent_domain": parent_domain})
    except Exception as e:
        app_logger.exception(f"KB entries error: {e}")
        return jsonify({"error": str(e), "entries": [], "map": None, "parent_domain": "none"}), 500


def _kb_domain_path(domain: str):
    """Resolve a KB domain to its directory, rejecting path traversal.

    Returns (path, error_response) — exactly one is non-None.
    """
    from agent_engine.tools.kb_tool import _get_kb_base_path
    if not domain or "/" in domain or "\\" in domain or domain in (".", ".."):
        return None, (jsonify({"error": "invalid domain"}), 400)
    kb_base = os.path.realpath(_get_kb_base_path())
    dpath = os.path.realpath(os.path.join(kb_base, domain))
    if os.path.commonpath([kb_base, dpath]) != kb_base or not os.path.isdir(dpath):
        return None, (jsonify({"error": "domain not found"}), 404)
    return dpath, None


def _kb_entry_path(dpath: str, filename: str):
    """Resolve an entry filename inside a domain dir, rejecting traversal
    and metadata files (``_map.md``, ``_domain_meta.json``)."""
    if (not filename or "/" in filename or "\\" in filename
            or filename in (".", "..") or filename.startswith("_")
            or not filename.endswith(".md")):
        return None
    fpath = os.path.realpath(os.path.join(dpath, filename))
    if os.path.commonpath([os.path.realpath(dpath), fpath]) != os.path.realpath(dpath):
        return None
    return fpath


@app.route("/api/kb/archive", methods=["POST"])
def api_kb_archive():
    """Archive or restore a KB entry (rename with/without 'archived_' prefix).

    Mirrors the agent's kb_archive / kb_unarchive tools so the user can
    manage entry visibility from the UI. Body: {domain, project_id,
    filename, action: 'archive' | 'unarchive'}.
    """
    try:
        data = request.get_json(silent=True) or {}
        domain = data.get("domain", "")
        filename = data.get("filename", "")
        action = data.get("action", "archive")
        if action not in ("archive", "unarchive"):
            return jsonify({"error": "action must be 'archive' or 'unarchive'"}), 400
        dpath, err = _kb_domain_path(domain)
        if err:
            return err
        assert dpath is not None  # narrowed by the err check above
        fpath = _kb_entry_path(dpath, filename)
        if not fpath or not os.path.isfile(fpath):
            return jsonify({"error": f"Entry not found: {filename}"}), 404
        if action == "archive":
            if filename.startswith("archived_"):
                return jsonify({"error": "Entry is already archived"}), 400
            new_name = "archived_" + filename
        else:
            if not filename.startswith("archived_"):
                return jsonify({"error": "Entry is not archived"}), 400
            new_name = filename[len("archived_"):]
        new_path = os.path.join(dpath, new_name)
        if os.path.exists(new_path):
            return jsonify({"error": f"Target already exists: {new_name}"}), 409
        os.rename(fpath, new_path)
        app_logger.info(f"KB {action}: {domain}/{filename} -> {new_name}")
        return jsonify({"ok": True, "filename": new_name, "action": action})
    except Exception as e:
        app_logger.exception(f"KB archive error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/kb/map", methods=["GET", "POST"])
def api_kb_map():
    """Read or manually replace a domain's mental map (_map.md).

    GET returns the raw file text (frontmatter + body) for editing.
    POST replaces the body, preserving existing frontmatter and
    refreshing title/type/domain/updated — same semantics as the
    agent's kb_update_map tool. Body: {domain, project_id, content}.
    """
    try:
        if request.method == "GET":
            domain = request.args.get("domain", "")
            dpath, err = _kb_domain_path(domain)
            if err:
                return err
            assert dpath is not None
            map_path = os.path.join(dpath, "_map.md")
            if not os.path.isfile(map_path):
                return jsonify({"raw": "", "exists": False})
            with open(map_path, "r", encoding="utf-8") as f:
                return jsonify({"raw": f.read(), "exists": True})
        data = request.get_json(silent=True) or {}
        domain = data.get("domain", "")
        content = data.get("content", "")
        if not isinstance(content, str):
            return jsonify({"error": "content must be a string"}), 400
        dpath, err = _kb_domain_path(domain)
        if err:
            return err
        assert dpath is not None
        map_path = os.path.join(dpath, "_map.md")
        fm = {}
        if os.path.isfile(map_path):
            try:
                with open(map_path, "r", encoding="utf-8") as f:
                    fm, _ = _parse_frontmatter(f.read())
            except Exception:
                fm = {}
        fm["title"] = f"{domain.title()} mental map"
        fm["type"] = "map"
        fm["domain"] = domain
        fm["updated"] = datetime.now().strftime("%Y-%m-%d")
        lines = ["---"]
        for key, val in fm.items():
            if isinstance(val, list):
                lines.append(f"{key}: [{', '.join(str(v) for v in val)}]")
            else:
                lines.append(f"{key}: {val}")
        lines.append("---")
        with open(map_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n\n" + content.strip() + "\n")
        app_logger.info(f"KB mental map manually edited: {domain}")
        return jsonify({"ok": True})
    except Exception as e:
        app_logger.exception(f"KB map error: {e}")
        return jsonify({"error": str(e)}), 500

@app.route("/api/kb/export", methods=["POST"])
def api_kb_export():
    """Export the KB to HTML, PDF, Confluence, or RAW markdown.
    
    Formats: html, confluence, raw, all_html, all_confluence, all_raw
    'all_*' formats export every domain into a single mega-document.
    """
    data = request.get_json(silent=True) or {}
    domain = data.get("domain", "")
    project_id = data.get("project_id", "")
    fmt = data.get("format", "html")
    app_logger.info(f"KB_EXPORT domain={domain} format={fmt}")
    
    # Instance-level KB base
    from agent_engine.tools.kb_tool import _get_kb_base_path
    kb_base = _get_kb_base_path()
    export_dir = _get_kb_exports_dir()

    def _read_entries(domain_path):
        """Read all non-archived entries from a domain directory."""
        entries = []
        for fname in sorted(os.listdir(domain_path)):
            if not fname.endswith(".md") or fname.startswith("_") or fname.startswith("archived_"):
                continue
            with open(os.path.join(domain_path, fname), "r", encoding="utf-8") as f:
                fm, body = _parse_frontmatter(f.read())
                entries.append({
                    "filename": fname,
                    "title": fm.get("title", fname),
                    "type": fm.get("type", "fact"),
                    "tags": fm.get("tags", []),
                    "created": fm.get("created", ""),
                    "updated": fm.get("updated", ""),
                    "content": body,
                })
        return entries

    def _read_map(domain_path):
        map_path = os.path.join(domain_path, "_map.md")
        if os.path.isfile(map_path):
            with open(map_path, "r", encoding="utf-8") as f:
                fm, body = _parse_frontmatter(f.read())
                return {"title": fm.get("title", ""), "content": body}
        return None

    if fmt.startswith("all_"):
        # --- Export ALL domains into a single mega-document ---
        base_fmt = fmt[4:]  # strip "all_" prefix
        if not os.path.isdir(kb_base):
            return jsonify({"error": "No KB base directory found"}), 404

        domain_names = sorted(
            d for d in os.listdir(kb_base)
            if os.path.isdir(os.path.join(kb_base, d))
        )
        if not domain_names:
            return jsonify({"error": "No KB domains found"}), 404

        all_map_entries = {}
        all_entries = {}
        for dn in domain_names:
            dd = os.path.join(kb_base, dn)
            all_map_entries[dn] = _read_map(dd)
            all_entries[dn] = _read_entries(dd)

        if base_fmt == "html":
            content = _export_html_all(domain_names, all_map_entries, all_entries)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_name = "kb_all_" + ts + ".html"
            fpath = os.path.join(export_dir, safe_name)
        elif base_fmt == "confluence":
            content = _export_confluence_all(domain_names, all_map_entries, all_entries)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_name = "kb_all_" + ts + ".txt"
            fpath = os.path.join(export_dir, safe_name)
        elif base_fmt == "raw":
            lines = [f"# Knowledge Base Export — ALL DOMAINS\n"]
            lines.append(f"# Format: RAW (full markdown with frontmatter)\n")
            lines.append(f"# Exported: {datetime.now().isoformat()}\n")
            lines.append(f"# Domains: {len(domain_names)}\n\n")
            for dn in domain_names:
                dd = os.path.join(kb_base, dn)
                lines.append(f"\n{'='*60}\n")
                lines.append(f"## Domain: {dn}\n")
                lines.append(f"{'='*60}\n\n")
                for fname in sorted(os.listdir(dd)):
                    if not fname.endswith(".md") or fname.startswith("_") or fname.startswith("archived_"):
                        continue
                    raw_path = os.path.join(dd, fname)
                    with open(raw_path, "r", encoding="utf-8") as rf:
                        raw_content = rf.read()
                    lines.append(f"\n{'─'*40}\n")
                    lines.append(f"### {fname}\n")
                    lines.append(f"{'─'*40}\n\n")
                    lines.append(raw_content)
                    lines.append("\n\n")
            content = "".join(lines)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_name = "kb_all_" + ts + "_raw.md"
            fpath = os.path.join(export_dir, safe_name)
        else:
            return jsonify({"error": f"Unknown format: {base_fmt}"}), 400

        with open(fpath, "w", encoding="utf-8") as f:
            f.write(content)
        app_logger.info(f"KB_EXPORT {fmt} saved: {fpath}")
        return jsonify({"status": "exported", "format": fmt, "path": fpath, "filename": safe_name})

    # --- Single domain export ---
    if not domain or not project_id:
        app_logger.warning(f"KB_EXPORT failed: domain or project_id missing")
        return jsonify({"error": "domain and project_id required"}), 400

    d = os.path.join(kb_base, domain)
    if not os.path.isdir(d):
        app_logger.warning(f"KB_EXPORT failed: domain dir not found {d}")
        return jsonify({"error": "Domain not found"}), 404

    map_entry = _read_map(d)
    entries = _read_entries(d)

    if fmt == "html":
        content = _export_html(domain, map_entry, entries)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = f"kb_{domain}_{ts}.html"
        fpath = os.path.join(export_dir, safe_name)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(content)
        app_logger.info(f"KB_EXPORT html saved: {fpath}")
        return jsonify({"status": "exported", "format": "html", "path": fpath, "filename": safe_name})

    elif fmt == "confluence":
        content = _export_confluence(domain, map_entry, entries)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = f"kb_{domain}_{ts}.txt"
        fpath = os.path.join(export_dir, safe_name)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(content)
        app_logger.info(f"KB_EXPORT confluence saved: {fpath}")
        return jsonify({"status": "exported", "format": "confluence", "path": fpath, "filename": safe_name})

    elif fmt == "raw":
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = f"kb_{domain}_{ts}_raw.md"
        fpath = os.path.join(export_dir, safe_name)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(f"# Knowledge Base Export — {domain.title()}\n")
            f.write(f"# Format: RAW (full markdown with frontmatter)\n")
            f.write(f"# Exported: {datetime.now().isoformat()}\n")
            f.write(f"# Entries: {len(entries)}\n\n")
            for fname in sorted(os.listdir(d)):
                if not fname.endswith(".md") or fname.startswith("_") or fname.startswith("archived_"):
                    continue
                raw_path = os.path.join(d, fname)
                with open(raw_path, "r", encoding="utf-8") as rf:
                    raw_content = rf.read()
                f.write(f"\n{'='*60}\n")
                f.write(f"## {fname}\n")
                f.write(f"{'='*60}\n\n")
                f.write(raw_content)
                f.write("\n\n")
        app_logger.info(f"KB_EXPORT raw saved: {fpath}")
        return jsonify({"status": "exported", "format": "raw", "path": fpath, "filename": safe_name})

    app_logger.warning(f"KB_EXPORT failed: unknown format {fmt}")
    return jsonify({"error": f"Unknown format: {fmt}"}), 400

def _export_html(domain: str, map_entry: Optional[dict], entries: list) -> str:
    """Generate a clean HTML export of the KB."""
    sections = []

    # Mental map
    if map_entry:
        sections.append(f"<section id='map'>")
        sections.append(f"<h1>{_esc(map_entry['title'])}</h1>")
        sections.append(f"<div class='map-content'>{_md_to_html(map_entry['content'])}</div>")
        sections.append(f"</section>")

    # Entries grouped by type
    by_type = {}
    for e in entries:
        t = e["type"]
        if t not in by_type:
            by_type[t] = []
        by_type[t].append(e)

    for t in sorted(by_type.keys()):
        sections.append(f"<section id='type-{t}'>")
        sections.append(f"<h2>{t.title()} ({len(by_type[t])})</h2>")
        for e in by_type[t]:
            sections.append(f"<article class='entry'>")
            sections.append(f"<h3>{_esc(e['title'])}</h3>")
            if e.get("tags"):
                tags = " ".join(f"<span class='tag'>{_esc(t)}</span>" for t in e["tags"])
                sections.append(f"<div class='meta'>{tags} &nbsp;|&nbsp; {e.get('created', '')} &nbsp;|&nbsp; Updated: {e.get('updated', '')}</div>")
            sections.append(f"<div class='entry-content'>{_md_to_html(e['content'])}</div>")
            sections.append(f"</article>")
        sections.append(f"</section>")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>KB Export — {domain.title()}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 800px; margin: 0 auto; padding: 2rem; color: #1a1a2e; line-height: 1.6; }}
  h1 {{ color: #16213e; border-bottom: 2px solid #0f3460; padding-bottom: 0.5rem; }}
  h2 {{ color: #0f3460; margin-top: 2rem; }}
  h3 {{ color: #1a1a2e; margin-top: 1.5rem; }}
  .entry {{ background: #f8f9fa; padding: 1rem; margin: 1rem 0; border-left: 3px solid #0f3460; border-radius: 4px; }}
  .meta {{ color: #666; font-size: 0.85rem; margin: 0.5rem 0; }}
  .tag {{ background: #e8eaf6; color: #3949ab; padding: 2px 8px; border-radius: 3px; font-size: 0.8rem; margin-right: 4px; }}
  .map-content {{ background: #e3f2fd; padding: 1rem; border-radius: 4px; margin: 1rem 0; }}
  .entry-content {{ margin-top: 0.5rem; }}
  .entry-content pre {{ background: #f5f5f5; padding: 0.75rem; overflow-x: auto; border-radius: 4px; }}
  .entry-content code {{ background: #f5f5f5; padding: 1px 4px; border-radius: 3px; }}
  @media print {{ body {{ max-width: 100%; padding: 1rem; }} .entry {{ break-inside: avoid; }} }}
</style>
</head>
<body>
<h1>Knowledge Base — {domain.title()}</h1>
<nav style="margin:1rem 0;padding:0.5rem 0;border-bottom:1px solid #ddd;">
  <a href="#map">Mental Map</a>
  {' | '.join(f'<a href="#type-{t}">{t.title()}</a>' for t in sorted(by_type.keys()))}
</nav>
{''.join(sections)}
</body>
</html>"""

def _export_confluence(domain: str, map_entry: Optional[dict], entries: list) -> str:
    """Generate Confluence-compatible wiki markup."""
    lines = [f"== Knowledge Base — {domain.title()} =="]
    lines.append("")

    if map_entry:
        lines.append(f"== {_esc(map_entry['title'])} ==")
        lines.append(map_entry["content"])
        lines.append("")

    for e in entries:
        lines.append(f"=== {_esc(e['title'])} (Type: {e['type']}) ===")
        if e.get("tags"):
            lines.append(f"Tags: {', '.join(e['tags'])}")
        lines.append(e["content"])
        lines.append("")

    return "\n".join(lines)


def _export_html_all(domain_names, map_entries, all_entries):
    """Generate a mega HTML export of ALL KB domains with full-text search."""
    nav_links = []
    sections_html = []
    search_index = []

    for domain in domain_names:
        entries = all_entries.get(domain, [])
        mentry = map_entries.get(domain)
        nav_links.append('<a href="#domain-' + _esc(domain) + '">' + _esc(domain.title()) + '</a>')

        sections_html.append('<section id="domain-' + _esc(domain) + '">')
        sections_html.append('<h1 style="font-size:1.8rem;margin-top:2rem;">' + _esc(domain.title()) + '</h1>')

        if mentry:
            sections_html.append('<div class="kb-map">')
            sections_html.append('<h2>Mental Map</h2>')
            sections_html.append('<div class="map-content">' + _md_to_html(mentry["content"]) + '</div>')
            sections_html.append('</div>')
            search_index.append({"domain": domain, "type": "map", "title": mentry["title"], "content": mentry["content"]})

        by_type = {}
        for e in entries:
            t = e["type"]
            if t not in by_type:
                by_type[t] = []
            by_type[t].append(e)

        type_links = []
        for t in sorted(by_type.keys()):
            type_links.append('<a href="#domain-' + _esc(domain) + '-type-' + _esc(t) + '">' + t.title() + '</a>')
            sections_html.append('<h2>' + t.title() + ' (' + str(len(by_type[t])) + ')</h2>')
            for e in by_type[t]:
                search_index.append({"domain": domain, "type": t, "title": e["title"], "content": e["content"]})
                sections_html.append("<article class='entry'>")
                sections_html.append("<h3>" + _esc(e["title"]) + "</h3>")
                if e.get("tags"):
                    tags = " ".join("<span class='tag'>" + _esc(t) + "</span>" for t in e["tags"])
                    sections_html.append("<div class='meta'>" + tags + " &nbsp;|&nbsp; " + e.get('created', '') + " &nbsp;|&nbsp; Updated: " + e.get('updated', '') + "</div>")
                sections_html.append("<div class='entry-content' data-searchable>" + _md_to_html(e["content"]) + "</div>")
                sections_html.append("</article>")

        if type_links:
            sections_html.append('<nav style="margin:0.5rem 0;">' + ' | '.join(type_links) + '</nav>')
        sections_html.append('</section>')

    nav_html = " | ".join(nav_links)
    search_json = json.dumps(search_index)

    css = """
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 900px; margin: 0 auto; padding: 2rem; color: #1a1a2e; line-height: 1.6; }
  h1 { color: #16213e; border-bottom: 2px solid #0f3460; padding-bottom: 0.5rem; }
  h2 { color: #0f3460; margin-top: 2rem; }
  h3 { color: #1a1a2e; margin-top: 1.5rem; }
  .entry { background: #f8f9fa; padding: 1rem; margin: 1rem 0; border-left: 3px solid #0f3460; border-radius: 4px; }
  .meta { color: #666; font-size: 0.85rem; margin: 0.5rem 0; }
  .tag { background: #e8eaf6; color: #3949ab; padding: 2px 8px; border-radius: 3px; font-size: 0.8rem; margin-right: 4px; }
  .map-content { background: #e3f2fd; padding: 1rem; border-radius: 4px; margin: 1rem 0; }
  .entry-content { margin-top: 0.5rem; }
  .entry-content pre { background: #f5f5f5; padding: 0.75rem; overflow-x: auto; border-radius: 4px; }
  .entry-content code { background: #f5f5f5; padding: 1px 4px; border-radius: 3px; }
  .search-bar { position:sticky;top:0;z-index:100;background:#fff;padding:12px 0;border-bottom:1px solid #ddd;margin-bottom:1rem; }
  .search-bar input { width:100%;padding:8px 12px;font-size:14px;border:1px solid #ccc;border-radius:4px;box-sizing:border-box; }
  .search-bar .search-info { font-size:12px;color:#666;margin-top:4px; }
  .no-results { display:none;text-align:center;padding:2rem;color:#666; }
  .highlight { background:#fff3cd;padding:1px 2px;border-radius:2px; }
  @media print { body { max-width:100%;padding:1rem; } .entry { break-inside:avoid; } .search-bar { display:none; } }
"""

    js = r"""
<script>
(function() {
  var index = SEARCH_INDEX_PLACEHOLDER;
  var input = document.getElementById('search-input');
  var info = document.getElementById('search-info');
  var noResults = document.getElementById('no-results');
  var sections = document.querySelectorAll('section[id^="domain-"]');

  function escapeHtml(s) {
    return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  }

  function highlightText(text, query) {
    if (!query) return text;
    var escaped = escapeHtml(text);
    var regex = new RegExp('(' + query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'gi');
    return escaped.replace(regex, '<span class="highlight">$1</span>');
  }

  function performSearch() {
    var query = input.value.trim().toLowerCase();
    var matchCount = 0;

    sections.forEach(function(sec) { sec.style.display = ''; });
    sections.forEach(function(sec) {
      sec.querySelectorAll('.entry').forEach(function(entry) { entry.style.display = ''; });
    });

    if (!query) {
      info.textContent = '';
      noResults.style.display = 'none';
      sections.forEach(function(sec) {
        sec.querySelectorAll('.entry-content').forEach(function(el) {
          if (el.hasAttribute('data-original')) el.innerHTML = el.getAttribute('data-original');
        });
      });
      return;
    }

    sections.forEach(function(sec) {
      sec.querySelectorAll('.entry').forEach(function(entry) {
        var contentEl = entry.querySelector('.entry-content');
        if (!contentEl) return;
        var titleEl = entry.querySelector('h3');
        var title = titleEl ? titleEl.textContent : '';
        var content = contentEl.textContent || '';
        var searchable = (title + ' ' + content).toLowerCase();
        if (searchable.indexOf(query) !== -1) {
          matchCount++;
          if (!contentEl.hasAttribute('data-original')) {
            contentEl.setAttribute('data-original', contentEl.innerHTML);
          }
          var originalContent = contentEl.getAttribute('data-original');
          contentEl.innerHTML = highlightText(originalContent, query);
          entry.style.display = '';
        } else {
          entry.style.display = 'none';
        }
      });
      var visible = sec.querySelectorAll('.entry');
      var anyVisible = false;
      visible.forEach(function(e) { if (e.style.display !== 'none') anyVisible = true; });
      if (!anyVisible) sec.style.display = 'none';
    });

    info.textContent = matchCount + ' match' + (matchCount !== 1 ? 'es' : '') + ' found.';
    noResults.style.display = matchCount === 0 ? 'block' : 'none';
  }

  sections.forEach(function(sec) {
    sec.querySelectorAll('.entry-content').forEach(function(el) {
      el.setAttribute('data-original', el.innerHTML);
    });
  });

  var debounceTimer;
  input.addEventListener('input', function() {
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(performSearch, 150);
  });

  window.expandAll = function() { sections.forEach(function(s) { s.style.display = ''; }); };
  window.collapseAll = function() { sections.forEach(function(s) { s.style.display = 'none'; }); };
})();
</script>
"""

    html_body = '\n'.join(sections_html)

    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>KB Export - All Domains</title>
<style>
""" + css + """
</style>
</head>
<body>
<h1>Knowledge Base - All Domains</h1>
<div class="search-bar">
  <input type="text" id="search-input" placeholder="Search all KB entries across all domains..." autocomplete="off">
  <div class="search-info" id="search-info"></div>
</div>
<nav style="margin:1rem 0;padding:0.5rem 0;border-bottom:1px solid #ddd;">
  <a href="#map-overview">Overview</a> | """ + nav_html + """
</nav>
<div id="map-overview" style="padding:1rem;margin-bottom:1rem;background:#f0f4f8;border-radius:4px;">
<h2>Overview</h2>
<p>Domains: """ + str(len(domain_names)) + """ | <a href="#" onclick="expandAll();return false;">Expand All</a> | <a href="#" onclick="collapseAll();return false;">Collapse All</a></p>
</div>
""" + html_body + """
<div class="no-results" id="no-results">No matching entries found.</div>
""" + js.replace("SEARCH_INDEX_PLACEHOLDER", search_json) + """
</body>
</html>"""


def _export_confluence_all(domain_names, map_entries, all_entries):
    """Generate a mega Confluence export of ALL KB domains."""
    lines = ["== Knowledge Base - ALL DOMAINS ==", ""]
    for domain in domain_names:
        lines.append("== " + _esc(domain.title()) + " ==")
        lines.append("")
        mentry = map_entries.get(domain)
        if mentry:
            lines.append("=== " + _esc(mentry["title"]) + " ===")
            lines.append(mentry["content"])
            lines.append("")
        for e in all_entries.get(domain, []):
            lines.append("=== " + _esc(e["title"]) + " (Type: " + e["type"] + ") ===")
            if e.get("tags"):
                lines.append("Tags: " + ", ".join(e["tags"]))
            lines.append(e["content"])
            lines.append("")
        lines.append("")
    return "\n".join(lines)


def _esc(s: str) -> str:
    """Escape HTML special characters."""
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

def _md_to_html(text: str) -> str:
    """Minimal Markdown to HTML converter."""
    if not text:
        return ""
    lines = text.split("\n")
    html_lines = []
    in_code = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_code:
                html_lines.append("</code></pre>")
                in_code = False
            else:
                html_lines.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            html_lines.append(line)
            continue
        if stripped.startswith("### "):
            html_lines.append(f"<h4>{_esc(stripped[4:])}</h4>")
        elif stripped.startswith("## "):
            html_lines.append(f"<h3>{_esc(stripped[3:])}</h3>")
        elif stripped.startswith("# "):
            html_lines.append(f"<h2>{_esc(stripped[2:])}</h2>")
        elif stripped.startswith("- "):
            html_lines.append(f"<li>{_md_inline(stripped[2:])}</li>")
        elif stripped.startswith("```"):
            pass
        elif stripped == "":
            html_lines.append("")
        else:
            html_lines.append(f"<p>{_md_inline(stripped)}</p>")
    return "\n".join(html_lines)

def _md_inline(text: str) -> str:
    """Convert inline Markdown (bold, italic, code)."""
    # Escape HTML first
    text = _esc(text)
    # Then handle inline code — backtick-wrapped text becomes <code>...</code>
    parts = []
    last = 0
    i = 0
    while i < len(text):
        if text[i] == '`' and (i == 0 or text[i-1] != '\\'):
            end = text.find('`', i + 1)
            if end != -1:
                parts.append(text[last:i])
                parts.append('<code>')
                parts.append(text[i+1:end])
                parts.append('</code>')
                last = end + 1
                i = end + 1
                continue
        i += 1
    parts.append(text[last:])
    return ''.join(parts)


# --- Routes: KB Exports serving ---
@app.route("/kb_exports/<path:filename>", methods=["GET"])
def api_serve_kb_export(filename):
    """Serve a KB export file."""
    app_logger.info(f"SERVE_EXPORT filename={filename}")
    export_dir = _get_kb_exports_dir()
    return send_from_directory(export_dir, filename)


@app.route("/api/kb/export/download", methods=["GET"])
def api_kb_export_download():
    """Download a KB export file by absolute path, bypassing path-segment issues."""
    export_dir = _get_kb_exports_dir()
    file_path = request.args.get("path", "")
    if not file_path:
        return jsonify({"error": "path parameter required"}), 400

    # Normalize: handle Windows backslashes and ensure we're within export dir
    file_path = os.path.normpath(file_path)
    # Separator-boundary check: a bare startswith() would let a sibling
    # directory whose name starts with the export dir's name (e.g.
    # "kb_exports_evil") pass as "inside" it.
    if file_path == export_dir or file_path.startswith(export_dir.rstrip(os.sep) + os.sep):
        rel = os.path.relpath(file_path, export_dir)
        # Security: reject path traversal
        if '..' in rel.split(os.sep):
            return jsonify({"error": "Invalid path"}), 400
        try:
            with open(file_path, 'rb') as f:
                from io import BytesIO
                data = BytesIO(f.read())
            from flask import send_file as flask_send_file
            return flask_send_file(data, as_attachment=True, download_name=rel)
        except FileNotFoundError:
            return jsonify({"error": "File not found: " + rel}), 404
        except OSError as e:
            return jsonify({"error": "Cannot read file: " + str(e)}), 500
    else:
        return jsonify({"error": "Path outside export directory"}), 400


# --- Routes: App Logs ---
@app.route("/api/logs", methods=["GET"])
def api_get_app_logs():
    """Return the last N lines of the app-wide log file."""
    lines = int(request.args.get("lines", 500))
    lines = min(max(lines, 1), 10000)  # clamp 1-10000
    try:
        if os.path.exists(_APP_LOG_FILE):
            with open(_APP_LOG_FILE, "r", encoding="utf-8") as f:
                all_lines = f.readlines()
            tail = all_lines[-lines:]
            return jsonify({"lines": [l.rstrip("\n") for l in tail], "total_lines": len(all_lines)})
        return jsonify({"lines": [], "total_lines": 0})
    except Exception as e:
        app_logger.error(f"LOGS error: {e}")
        return jsonify({"error": str(e), "lines": [], "total_lines": 0}), 500


@app.route("/api/logs/engine/<job_id>", methods=["GET"])
def api_get_engine_log(job_id):
    """Return the last N lines of a specific engine's log file."""
    lines = int(request.args.get("lines", 500))
    lines = min(max(lines, 1), 10000)
    try:
        # Search for the engine's temp log or archived log.txt
        log_path = None
        # Check current output dirs
        for pid_dir in os.listdir(_AIB_INSTANCE):
            pid_path = os.path.join(_AIB_INSTANCE, pid_dir)
            if not os.path.isdir(pid_path):
                continue
            for subdir_name in ["output", "tools"]:
                subdir = os.path.join(pid_path, subdir_name)
                if not os.path.isdir(subdir):
                    continue
                for fname in os.listdir(subdir):
                    fpath = os.path.join(subdir, fname)
                    if os.path.isfile(fpath) and (fname == "log.txt" or (fname.startswith(".log_") and fname.endswith(".tmp"))):
                        # Check if this log belongs to our job_id
                        with open(fpath, "r", encoding="utf-8") as lf:
                            first_lines = "".join(lf.readlines()[:5])
                        if job_id in first_lines or job_id in fpath:
                            log_path = fpath
                            break
                if log_path:
                    break
            if log_path:
                break
        # Also check archive dirs
        if not log_path:
            for pid_dir in os.listdir(_AIB_INSTANCE):
                pid_path = os.path.join(_AIB_INSTANCE, pid_dir)
                if not os.path.isdir(pid_path):
                    continue
                for archive_name in os.listdir(pid_path):
                    archive_path = os.path.join(pid_path, archive_name)
                    if not archive_name.startswith("archive_") or not os.path.isdir(archive_path):
                        continue
                    log_candidate = os.path.join(archive_path, "log.txt")
                    if os.path.isfile(log_candidate) and job_id in log_candidate:
                        log_path = log_candidate
                        break
                if log_path:
                    break
        if not log_path:
            return jsonify({"lines": [], "total_lines": 0, "note": f"No engine log found for job_id={job_id}"})
        with open(log_path, "r", encoding="utf-8") as f:
            all_lines = f.readlines()
        tail = all_lines[-lines:]
        return jsonify({"lines": [l.rstrip("\n") for l in tail], "total_lines": len(all_lines), "log_path": log_path})
    except Exception as e:
        app_logger.error(f"ENGINE_LOG error for {job_id}: {e}")
        return jsonify({"error": str(e), "lines": [], "total_lines": 0}), 500


# --- Routes: Project Steps & Status ---
@app.route("/api/projects/<pid>/steps", methods=["GET"])
def api_project_steps(pid):
    """Get all persisted step files for a project, ordered by step number."""
    project, projects = get_project(pid)
    if not project:
        return jsonify({"error": "Project not found"}), 404

    output_dir = project.get("output_dir", "")
    if not output_dir:
        output_dir = os.path.join(_AIB_INSTANCE, pid, "output")

    step_log = os.path.join(output_dir, "steps.jsonl")
    if os.path.exists(step_log):
        steps = []
        with open(step_log, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        step_data = json.loads(line)
                        if "timestamp" not in step_data:
                            step_data["timestamp"] = time.time()
                        steps.append(step_data)
                    except json.JSONDecodeError:
                        pass
        return jsonify({"pid": pid, "steps": steps, "count": len(steps)})

    return jsonify({"pid": pid, "steps": [], "count": 0})


@app.route("/api/projects/<pid>/status", methods=["GET"])
def api_project_status(pid):
    """Get the current status of a project."""
    project, projects = get_project(pid)
    if not project:
        return jsonify({"error": "Project not found"}), 404

    status = project.get("status", "idle")
    with _running_engines_lock:
        if pid in _running_engines:
            status = "running"

    # Get pending tools if running
    pending_tools = []
    output_dir = project.get("output_dir", "")
    if output_dir:
        try:
            from agent_engine import get_registry
            reg = get_registry()
            pending = reg.get_project_pending_tools(output_dir)
            if pending:
                pending_tools = pending
        except Exception:
            pass

    return jsonify({
        "pid": pid,
        "status": status,
        "output_dir": output_dir,
        "pending_tools": pending_tools,
    })


@app.route("/api/projects/<pid>/response", methods=["GET"])
def api_project_response(pid):
    """Return the current LLM response from current_response.txt."""
    project, projects = get_project(pid)
    if not project:
        return jsonify({"error": "Project not found"}), 404

    output_dir = project.get("output_dir", "")
    if not output_dir:
        output_dir = os.path.join(_AIB_INSTANCE, pid, "output")

    response_file = os.path.join(output_dir, "current_response.txt")
    if os.path.exists(response_file):
        try:
            with open(response_file, 'r', encoding='utf-8') as f:
                return jsonify({"response": f.read()})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    return jsonify({"response": ""})


# --- View Page Route ---
@app.route("/view/<project_id>", methods=["GET"])
@app.route("/view/<project_id>/", methods=["GET"])
def view_project(project_id):
    """Serve the standalone view page for a project."""
    project, _ = get_project(project_id)
    if not project:
        return jsonify({"error": "Project not found"}), 404
    return render_template("view.html")


# --- Routes: Project Delete ---
@app.route("/api/projects/<pid>", methods=["DELETE"])
def api_delete_project(pid):
    """Delete a project and stop any running engine."""
    # Stop the running engine first
    with _running_engines_lock:
        engine_info = _running_engines.pop(pid, None)

    if engine_info:
        stop_event = engine_info.get("engine_stop")
        if stop_event:
            stop_event.set()

    # Wait for the engine thread to release its lock (if it acquired it).
    # Do NOT try to release it ourselves — that causes double-release.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with _lock_flags_lock:
            flag = _lock_acquired_flags.get(pid)
        if flag is None:
            break
        time.sleep(0.05)

    delete_project_file(pid)
    return jsonify({"status": "deleted"})


# === Comprehensive UI State Endpoint ===
@app.route("/api/state", methods=["GET"])
def api_get_state():
    """Return the complete UI state payload — everything the UI needs in one call."""
    show_archived = request.args.get('archived', 'false').lower() == 'true'

    # 1. Projects (with embedded running status)
    projects = load_projects()

    with _running_engines_lock:
        running_snapshot = dict(_running_engines)

    for p in projects:
        if p.get("id") in running_snapshot:
            p["status"] = "running"
        elif p.get("status") not in ("running",):
            # Keep project's own status if not overridden by running
            pass

    if not show_archived:
        projects = [p for p in projects if not p.get("isArchived")]

    # 2. Running engines info
    running_info = []
    for pid, info in running_snapshot.items():
        project, _ = get_project(pid)
        proj_name = project.get("name", "Unknown") if project else "Unknown"
        running_info.append({
            "project_id": pid,
            "project_name": proj_name,
            "status": "running",
            "output_dir": info.get("output_dir", ""),
        })

    # 3. Settings
    settings = get_settings()

    # 4. Chats count
    try:
        chat_count = len([f for f in os.listdir(CHATS_DIR) if f.endswith('.json')]) if os.path.isdir(CHATS_DIR) else 0
    except Exception:
        chat_count = 0

    # 6. Live-view data for running projects
    live_data = {}
    for rpid, rinfo in running_snapshot.items():
        output_dir = rinfo.get("output_dir", "")
        project, _ = get_project(rpid)
        live_entry: Dict[str, Any] = {
            "project_steps": None,
            "project_status": "running",
            "pending_tools": None,
            "agent_response": None,
        }
        if output_dir:
            step_log = os.path.join(output_dir, "steps.jsonl")
            if os.path.exists(step_log):
                steps = []
                with open(step_log, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                steps.append(json.loads(line))
                            except json.JSONDecodeError:
                                pass
                live_entry["project_steps"] = steps

            try:
                from agent_engine import get_registry
                reg = get_registry()
                pending = reg.get_project_pending_tools(output_dir)
                if pending:
                    live_entry["pending_tools"] = pending
            except Exception:
                pass

            response_file = os.path.join(output_dir, "current_response.txt")
            if os.path.exists(response_file):
                try:
                    with open(response_file, 'r', encoding='utf-8') as f:
                        live_entry["agent_response"] = f.read()
                except Exception:
                    pass

        live_data[rpid] = live_entry

    return jsonify({
        "projects": projects,
        "running": running_info,
        "settings": settings,
        "chat_count": chat_count,
        "live": live_data,
        "timestamp": datetime.now().isoformat(),
    })


# --- App System Log ---

def _find_available_port(start_port=5056, max_attempts=50):
    """Find next available port starting from start_port."""
    import socket
    for port in range(start_port, start_port + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(('127.0.0.1', port))
                return port
            except OSError:
                continue
    return start_port

import webbrowser
import threading

# ---------------------------------------------------------------------------
# Logging: suppress verbose werkzeug/HTTP request logs
# ---------------------------------------------------------------------------
logging.getLogger("werkzeug").setLevel(logging.ERROR)
logging.getLogger("flask").setLevel(logging.ERROR)

# --- Initialize settings at module load time ---
def _init_settings():
    """Load settings and sync to engine config at module import time."""
    load_settings()
    from agent_engine.config import set_global_settings
    set_global_settings(get_settings())
    try:
        from agent_engine.tools import get_registry
        registry = get_registry()
        shared_dir = get_settings().get('shared_tools_dir', '')
        if shared_dir:
            registry.set_shared_tools_dir(shared_dir)
        else:
            registry.set_shared_tools_dir('')
    except Exception:
        pass

_init_settings()

# --- Start App ---
if __name__ == '__main__':
    init_directories()

    _server_port = _find_available_port()

    def _open_browser():
        try:
            webbrowser.open(f"http://127.0.0.1:{_server_port}/")
        except Exception:
            pass

    threading.Timer(2.0, _open_browser).start()

    app.run(port=_server_port, debug=False, threaded=True, use_reloader=False)
