# AI-Builder

An agentic, multi-step code-revision engine with a web UI. Give it a project directory and natural-language instructions — it explores the codebase, reads files, makes edits, verifies syntax, and iterates until the task is done.

---

## Table of Contents

- [Features](#features)
- [Architecture](#architecture)
- [Tools](#tools)
- [JSON Tool Format](#json-tool-format)
- [Configuration](#configuration)
- [Quick Start](#quick-start)
- [API Reference](#api-reference)
- [Security Model](#security-model)
- [Testing](#testing)

---

## Features

- **Multi-step agentic loop** — The engine calls an LLM, parses tool calls, executes tools, feeds results back, and repeats until the task is complete or `max_steps` is reached.
- **18 built-in tools** — Filesystem exploration, reading, writing, editing, searching, syntax checking, JAR decompilation, tool creation, and user communication.
- **OpenAI-compatible LLM endpoint** — Works with Ollama, LM Studio, vLLM, Azure AI, or any OpenAI-compatible API.
- **JSON tool-call format** — The LLM outputs a single JSON object per response with `tool`, `params`, and optional `rationale` fields. Tolerant parsing handles trailing commas, single quotes, and actual newlines inside string values.
- **Bounded tool execution** — Every tool call is validated against a security layer that prevents path traversal outside the project root.
- **Tool approval flow** — Use `create_tool` to propose new project-local tools. They are staged for user approval and only become available after approval.
- **Live instruction injection** — While a job is running, drop a `live_instruction.txt` file into the output directory to give the agent mid-run updates.
- **User input pauses** — The agent can pause via `request_user_input` to ask the user questions mid-run.
- **Flask web UI** — Manage projects, start jobs, monitor progress, and view step-by-step logs through a browser.

---

## Architecture

```
┌─────────────────────────────────────────────────────┐
│                    Flask Web UI                      │
│              (app.py + static/ + templates/)         │
└──────────────────┬──────────────────────────────────┘
                   │ HTTP / JSON
                   ▼
┌─────────────────────────────────────────────────────┐
│                   app.py (Flask)                     │
│  • Project CRUD, job queue, worker thread           │
│  • SSE live feed for step-by-step updates           │
└──────────────────┬──────────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────────┐
│              agent_engine /                          │
│                                                     │
│  ┌─────────────┐  ┌──────────────┐  ┌────────────┐ │
│  │  EngineConfig│  │  LLMClient   │  │ ToolRegistry│ │
│  │  (env vars)  │  │ (streaming   │  │  (18 tools) │ │
│  │              │  │  OpenAI API) │  │            │ │
│  └─────────────┘  └──────────────┘  └─────┬──────┘ │
│                                            │        │
│  ┌─────────────────────────────────────────┼──────┐ │
│  │           AgentEngine (orchestrator)    │      │ │
│  │  • build_system_prompt()               │      │ │
│  │  • parse_tool_calls()                  │      │ │
│  │  • run() — main agentic loop           │      │ │
│  └─────────────────────────────────────────┼──────┘ │
│                                            │        │
│  ┌─────────────────────────────────────────┼──────┐ │
│  │         agent_engine/tools/             │      │ │
│  │  files.py   checkers.py  misc.py       │      │ │
│  │  search.py   base.py   __init__.py     │      │ │
│  └─────────────────────────────────────────┼──────┘ │
│                                            │        │
│  ┌─────────────────────────────────────────┼──────┐ │
│  │         agent_engine/security.py       │      │ │
│  │  • ensure_under_root()                 │      │ │
│  │  • validate_tool_params()              │      │ │
│  └─────────────────────────────────────────┘      │ │
└─────────────────────────────────────────────────────┘
                   │
                   ▼
┌─────────────────────────────────────────────────────┐
│              Project Root (bounded)                  │
│  src/  tests/  requirements.txt  README.md          │
└─────────────────────────────────────────────────────┘
```

### Key components

| Component | Role |
|---|---|
| `AgentEngine` | Orchestrates the agentic loop: LLM → parse → execute → feedback → repeat |
| `LLMClient` | Streams responses from an OpenAI-compatible endpoint with early cutoff on complete JSON |
| `ToolRegistry` | Registers and dispatches tool calls with parameter validation |
| `EngineConfig` | Reads all runtime configuration from environment variables |
| `Security` layer | Validates every file path stays within the project root |
| `JobStateRepo` | In-memory job state repository for real-time status tracking |

---

## Tools

| Tool | Description |
|---|---|
| `list_directory` | List files and directories in a directory |
| `list_directory_deep` | Recursively list files up to a given depth |
| `search_files` | Glob-style file name search (`*.py`, `**/*.java`) |
| `search_files_dir` | File name search within a specific subdirectory |
| `grep_code` | Search file contents for text patterns |
| `grep_code_dir` | Grep within a specific subdirectory |
| `read_file` | Read file contents with line numbers (truncated as needed) |
| `read_file_range` | Read a specific line range from a large file |
| `read_full_file` | Read entire file with no truncation |
| `write_file` | Write or overwrite a file (creates parent dirs) |
| `edit_file` | Targeted edit using line-number ranges |
| `delete_file` | Delete a file (blocks `.bak` / `.backup`) |
| `decompile_jar` | Decompile a JAR file to extract Java source |
| `check_syntax` | Syntax check for Python, Java, C#, JS/TS, HTML, CSS, XML, JSON |
| `create_tool` | Propose a new project-local tool for user approval |
| `respond_to_user` | Send a message to the user |
| `request_user_input` | Pause the agent and request input from the user |
| `task_completed` | Signal that the task is complete with a summary |

---

## JSON Tool Format

The LLM's response must be exactly one JSON object:

```json
{
  "tool": "list_directory",
  "params": {
    "path": "."
  },
  "rationale": "Starting the exploration by listing the root directory."
}
```

| Field | Required | Description |
|---|---|---|
| `tool` | Yes | Tool name (must match an available tool) |
| `params` | Yes | Object with parameter key-value pairs |
| `rationale` | No | Optional explanation of reasoning |

The parser is tolerant — it handles trailing commas, single quotes, and actual newlines inside string values.

---

## Configuration

All configuration is via environment variables:

| Variable | Default | Description |
|---|---|---|
| `AIB_ROOT` / `ROOT_DIRECTORY` | `os.getcwd()` | Project root directory |
| `CUSTOM_ENDPOINT_URL` | — | OpenAI-compatible API endpoint |
| `CUSTOM_MODEL_NAME` | — | Model name to use |
| `CUSTOM_API_KEY` | — | API key (optional) |
| `CUSTOM_VERIFY_SSL` | `false` | Verify SSL certificates |
| `CUSTOM_TIMEOUT` | `300` | LLM call timeout in seconds |
| `AIB_MAX_STEPS` | `50` | Maximum agentic steps per job |
| `AIB_MAX_TOOL_RESULT_LENGTH` | `10000` | Max characters in tool result content |
| `JD_CLI_PATH` | — | Path to `jd-cli` for JAR decompilation |
| `JAVA_HOME` | — | Java home directory |
| `DOTNET_CLI_PATH` | — | Path to `dotnet` CLI |

---

## Quick Start

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Set environment variables

```bash
export CUSTOM_ENDPOINT_URL=http://localhost:11434/v1
export CUSTOM_MODEL_NAME=llama3.1
export CUSTOM_API_KEY=""
export AIB_MAX_STEPS=20
```

### 3. Run the app

```bash
python app.py
```

Open `http://localhost:5000` in your browser.

### 4. Create a project and run a job

1. Click **New Project** and enter a name and root directory path.
2. Click **Run** to start the agentic engine.
3. Watch the step-by-step log as the agent explores, edits, and verifies your code.

### 5. Run tests

```bash
python -m pytest tests/ -v
```

---

## API Reference

### Start a job

```
POST /api/agent/run
{
  "project_id": "uuid",
  "instructions": "Add a hello function to main.py"
}
```

### Get job status

```
GET /api/queue
```

Returns running jobs and their current status.

### Get job history

```
GET /api/agent/history/<job_id>
```

Returns the complete step history for a job.

### Inject live instructions

Write to: `<output_dir>/<job_id>/live_instruction.txt`

The engine reads and clears this file each step, allowing mid-run updates.

---

## Security Model

- **Path bounding** — Every tool call passes through `ensure_under_root()` which resolves the path and verifies it stays within the project root. Path traversal via `../` is rejected.
- **Allowed absolute paths** — Absolute paths in `/tmp/` and `/var/tmp/` are permitted for task instructions that need system-wide files.
- **Parameter validation** — All tool parameters are validated against their schema before execution.
- **Backup file protection** — `delete_file` refuses to delete `.bak` or `.backup` files.
- **Tool approval** — `create_tool` stages new tools for user review before they become available.

---

## Testing

```bash
# Run all tests
python -m pytest tests/ -v

# Run specific test file
python -m pytest tests/test_suite.py -v
```

The test suite covers:
- **Parser tests** — JSON tool-call parsing, trailing commas, single quotes, edge cases
- **Engine tests** — Full agentic loop with mocked LLM, tool execution, step history
- **State isolation** — Concurrent job isolation
- **Tool approval flow** — Create, approve, and use new tools
- **E2E tests** — Full integration with mock LLM server

---

## License

See [LICENSE](LICENSE) for details.
