"""Agent Engine - the main orchestrator."""

import os
import re
import json
import logging
import time
import uuid
import subprocess
import platform
import sys
import threading as _threading
from typing import Any, Dict, List, Optional, Tuple
from agent_engine.config import EngineConfig
from agent_engine._paths import get_exe_dir
from agent_engine.security import SecurityError, ToolError, EngineError
from agent_engine.tools import get_registry
from agent_engine.tools.base import ToolResult


import random as _random
import time as _time
import urllib.error as _urllib_error


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token for English/code."""
    return max(1, len(text) // 4)


def _trim_messages_to_context(messages: List[Dict[str, str]], system_prompt: str,
                               max_tokens: int) -> List[Dict[str, str]]:
    """Trim conversation history so total tokens stay within max_tokens.

    Keeps system prompt + last N messages.  max_tokens==0 means unlimited.
    Only trims when the total actually exceeds the budget.
    """
    if max_tokens <= 0:
        return messages

    system_tokens = _estimate_tokens(system_prompt)

    # Start with all messages, trim from the beginning (oldest) until we fit
    trimmed = list(messages)
    while len(trimmed) > 1:  # keep at least the system prompt
        total = system_tokens + sum(_estimate_tokens(m.get("content", "")) for m in trimmed[1:])
        if total <= max_tokens:
            break
        # Remove the oldest non-system message (index 1)
        trimmed.pop(1)

    return trimmed


# ---------------------------------------------------------------------------
# Runaway-token guard: if the LLM produces more than this many chars without
# emitting a tool-call marker, the response is truncated and the engine will
# retry on the next loop iteration (the format reminder will be re-sent).
# ---------------------------------------------------------------------------
_RUNAWAY_CHAR_THRESHOLD = 5000


class LLMClient:
    """Interface for calling the LLM (OpenAI-compatible endpoint)."""

    MAX_RETRIES = 3
    BASE_DELAY = 2.0  # seconds
    MAX_CALL_TIME = 7200  # seconds - hard timeout per LLM call

    def __init__(self, max_context_tokens: int = 0, max_output_tokens: int = 0,
                 audit_dir: Optional[str] = None, stop_event=None,
                 terminated_event=None):
        self._prompt_file_counter = 0
        self._max_context_tokens = max_context_tokens
        self._max_output_tokens = max_output_tokens
        self._audit_dir = audit_dir
        self.was_runaway = False
        self._stop_event = stop_event  # Optional: signal to abort mid-stream
        self._terminated_event = terminated_event  # Optional: stronger abort signal
        if self._audit_dir:
            os.makedirs(self._audit_dir, exist_ok=True)

    def _audit_filename(self, step: int) -> Tuple[str, str]:
        """Return (request_file, response_file) paths for a given step."""
        if not self._audit_dir:
            return "", ""
        ts = time.time()
        tick = f"{ts:016.6f}".replace('.', '')[:16]  # 16-digit numeric tick for natural sort
        req = os.path.join(self._audit_dir, f"{tick}_step{step}_request.json")
        resp = os.path.join(self._audit_dir, f"{tick}_step{step}_response.json")
        return req, resp

    def call(self, messages: List[Dict[str, str]], response_file: Optional[str] = None,
             system_prompt: str = "", step: int = 0) -> Dict[str, Any]:
        """Call the LLM with retry logic and context trimming.

        Returns a dict with:
          - 'content': the LLM response text
          - 'raw_request': the full request JSON (truncated to 3000 chars)
          - 'raw_response': the full response text (truncated to 2000 chars)
        """
        last_err = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                return self._call_custom_endpoint(messages, response_file, system_prompt, step)
            except Exception as e:
                last_err = e
                if attempt < self.MAX_RETRIES:
                    delay = self.BASE_DELAY * (2 ** (attempt - 1))
                    jitter = delay * (0.5 + 0.5 * _random.random())
                    _time.sleep(jitter)
        raise EngineError(f"LLM call failed after {self.MAX_RETRIES} attempts: {last_err}")

    def is_aborted(self) -> bool:
        """Check if the LLM call should be aborted (stop or terminated signal)."""
        if self._stop_event and self._stop_event.is_set():
            return True
        if hasattr(self, '_terminated_event') and self._terminated_event and self._terminated_event.is_set():
            return True
        return False

    def _call_custom_endpoint(self, messages: List[Dict[str, str]],
                              response_file: Optional[str], system_prompt: str,
                              step: int = 0) -> Dict[str, Any]:
        """Call a custom OpenAI-compatible endpoint (Ollama, LM Studio, vLLM, etc.).

        Returns a dict with:
          - 'content': the LLM response text
          - 'raw_request': the full request JSON (truncated to 3000 chars)
          - 'raw_response': the full response text (truncated to 2000 chars)
        """
        import ssl

        endpoint_url = EngineConfig.get_custom_endpoint_url()
        api_key = EngineConfig.get_custom_api_key()
        model_name = EngineConfig.get_custom_model_name()
        timeout = EngineConfig.get_timeout()

        if not all([endpoint_url, model_name]):
            raise EngineError("Missing custom endpoint credentials: CUSTOM_ENDPOINT_URL and CUSTOM_MODEL_NAME required")

        # Trim messages to context budget
        if self._max_context_tokens > 0 and system_prompt:
            messages = _trim_messages_to_context(messages, system_prompt, self._max_context_tokens)

        # Build OpenAI-format messages
        openai_messages = []
        for msg in messages:
            openai_messages.append({
                "role": msg["role"],
                "content": msg["content"],
            })

        # --- Audit: log the full request ---
        req_file, resp_file = self._audit_filename(step)
        if req_file:
            audit_payload = {
                "step": step,
                "timestamp": time.time(),
                "model": model_name,
                "endpoint": endpoint_url,
                "message_count": len(openai_messages),
                "messages": openai_messages,
            }
            with open(req_file, 'w', encoding='utf-8') as f:
                json.dump(audit_payload, f, indent=2, ensure_ascii=False)

        payload: Dict[str, Any] = {
            "model": model_name,
            "messages": openai_messages,
            "stream": True,
        }
        # Stop the model from generating after a complete tool call block.
        # The LLM is told in the system prompt it will be cut off after
        # [TOOL_END], so it should produce exactly one tool call and stop.
        payload["stop"] = ["[TOOL_END]", "[END_TOOL_CALL]"]
        if self._max_output_tokens > 0:
            payload["max_tokens"] = self._max_output_tokens

        # Build headers (redact API key for audit)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        # Serialize the full request for raw_response
        full_request_json = json.dumps(payload, indent=2)

        # Handle SSL verification
        verify_ssl = EngineConfig.get_custom_verify_ssl()
        if verify_ssl:
            context = ssl.create_default_context()
        else:
            context = ssl._create_unverified_context()

        data = json.dumps(payload).encode('utf-8')

        content = ""
        reasoning = ""
        call_start = time.time()

        try:
            # Use http.client directly so we can set a socket timeout that
            # lets us check the stop event between network reads.
            # Use the configured timeout so slow models can produce output
            # without triggering socket timeouts, while still allowing the
            # stop event to be checked periodically.
            import http.client as _http_client
            from urllib.parse import urlparse as _urlparse

            parsed = _urlparse(endpoint_url)
            # Use config timeout for socket timeout; clamp minimum to 30s so
            # we don't disconnect from very small timeout values.
            _socket_timeout = max(30, int(timeout))
            if parsed.scheme == "https":
                conn = _http_client.HTTPSConnection(
                    parsed.hostname,
                    port=parsed.port or 443,
                    context=context,
                    timeout=_socket_timeout,
                )
            else:
                conn = _http_client.HTTPConnection(
                    parsed.hostname,
                    port=parsed.port or 80,
                    timeout=_socket_timeout,
                )

            # Build request headers
            req_headers = {"Content-Type": "application/json"}
            if api_key:
                req_headers["Authorization"] = f"Bearer {api_key}"

            conn.request(
                "POST",
                parsed.path or "/",
                body=data,
                headers=req_headers,
            )

            with conn.getresponse() as response:
                buf = ""
                while True:
                    # Check for user-initiated stop/terminate signal at a regular interval
                    now = time.time()
                    if self.is_aborted() or now - call_start > self.MAX_CALL_TIME:
                        if self.is_aborted():
                            logging.info("Stop/terminate event set during LLM streaming — aborting.")
                        elif now - call_start > self.MAX_CALL_TIME:
                            logging.warning(
                                f"LLM call timed out after {self.MAX_CALL_TIME}s "
                                f"(step {step})"
                            )
                        break

                    chunk = response.read(4096)
                    if not chunk:
                        break

                    buf += chunk.decode('utf-8', errors='replace')

                    # Process complete lines from the buffer
                    while '\n' in buf:
                        line, buf = buf.split('\n', 1)
                        line = line.strip()
                        if not line.startswith('data: '):
                            continue
                        data_str = line[6:]
                        if data_str == '[DONE]':
                            buf = ""  # clear buffer on DONE
                            break
                        try:
                            sdata = json.loads(data_str)
                            delta = sdata.get('choices', [{}])[0].get('delta', {})
                            # Prefer 'content' for the final response. Some models
                            # (e.g. Qwen with native thinking) only output
                            # 'reasoning_content' and never emit 'content'.
                            # In that case, fall back to the reasoning stream.
                            c = delta.get('content')
                            if c:
                                content += c
                                if response_file and len(content) % 100 == 0:
                                    with open(response_file, 'w', encoding='utf-8') as rf:
                                        rf.write(content)
                                # Early cutoff: if a complete tool call block is present,
                                # stop reading the stream — the model has finished its
                                # response and will be stopped by the `stop` parameter.
                                if 'TOOL_START]' in content and 'TOOL_END]' in content:
                                    break
                                # Runaway guard: watch for the START of a tool call.
                                # If the model produces more than the threshold without
                                # emitting [TOOL_START], truncate so the engine retries
                                # on the next iteration (the format reminder will be
                                # re-sent).  Once [TOOL_START] is seen, stop counting
                                # — the block will be caught by the [TOOL_END] early-cutoff above.
                                if _RUNAWAY_CHAR_THRESHOLD > 0 and 'TOOL_START]' not in content and len(content) > _RUNAWAY_CHAR_THRESHOLD:
                                    logging.warning(
                                            f"Runaway response truncated at {_RUNAWAY_CHAR_THRESHOLD} chars "
                                            f"with no tool call start (step {step}). "
                                            f"Response length: {len(content)} chars."
                                        )
                                    self.was_runaway = True
                                    content = content[:_RUNAWAY_CHAR_THRESHOLD]
                                    break
                            # Collect reasoning as fallback (only when content is empty)
                            r = delta.get('reasoning_content')
                            if r:
                                reasoning += r
                        except json.JSONDecodeError:
                            continue
        except Exception as e:
            # http.client doesn't have HTTPError; map socket/connection errors
            raise EngineError(f"Custom endpoint call failed: {e}")

        # If the model only outputs reasoning_content (no 'content' chunks),
        # use the reasoning stream as the response. This handles models like
        # Qwen with native thinking enabled.
        if not content and reasoning:
            content = reasoning

        # --- Audit: log the full response ---
        if resp_file:
            audit_response = {
                "step": step,
                "timestamp": time.time(),
                "model": model_name,
                "content": content,
                "reasoning": reasoning,
                "total_chars": len(content),
            }
            with open(resp_file, 'w', encoding='utf-8') as f:
                json.dump(audit_response, f, indent=2, ensure_ascii=False)

        # Return raw request and response for SSE streaming
        return {
            "content": content,
            "raw_request": full_request_json,
            "raw_response": content,
        }


# ====================================================================
# Prefixed marker system
# ====================================================================

def _prefixed_markers(prefix: str = "") -> Dict[str, str]:
    """Return a dict of marker_name → prefixed_marker for the given prefix.

    When prefix is set, ALL tool format markers are prefixed so that the agent
    cannot match unprefixed markers in source code it reads during review.
    """
    if prefix:
        return {
            "TOOL_START": f"[{prefix}_TOOL_START]",
            "TOOL_END": f"[{prefix}_TOOL_END]",
            "TOOL_NAME": f"[{prefix}_TOOL_NAME]",
            "PARAM": f"[{prefix}_PARAM]",
            "PARAM_END": f"[{prefix}_PARAM_END]",
            "RATIONALE": f"[{prefix}_RATIONALE]",
        }
    return {
        "TOOL_START": "[TOOL_START]",
        "TOOL_END": "[TOOL_END]",
        "TOOL_NAME": "[TOOL_NAME]",
        "PARAM": "[PARAM]",
        "PARAM_END": "[PARAM_END]",
        "RATIONALE": "[RATIONALE]",
    }


def _marker(prefix: str, key: str) -> str:
    """Get a single prefixed marker string."""
    return _prefixed_markers(prefix).get(key, key)


def build_system_prompt(tools: List[Dict[str, Any]], instance_prefix: str = "") -> str:
    """Build the system prompt that defines the agentic workflow.

    Args:
        tools: List of tool definitions from the registry.
        instance_prefix: Optional prefix. When set, ALL tool format markers
            ([TOOL_START], [TOOL_NAME], [PARAM], etc.)
            and tool names are prefixed so the agent cannot match unprefixed
            markers in source code it reads during review.
    """
    m = _marker(instance_prefix, "TOOL_START")
    m_end = _marker(instance_prefix, "TOOL_END")
    m_name = _marker(instance_prefix, "TOOL_NAME")
    m_param = _marker(instance_prefix, "PARAM")
    m_rat = _marker(instance_prefix, "RATIONALE")

    tool_defs = ""
    for t in tools:
        # Tool names are listed without prefix — only markers are prefixed
        # so the agent can't match unprefixed markers in source code it reads.
        tool_defs += f"\n  - {t['name']}: {t['description']}"
        if t.get('parameters'):
            tool_defs += "\n    Required parameters:"
            for pk, pv in t['parameters'].items():
                tool_defs += f"\n      - {pk}: {pv}"

    example_block = (
        f"{m}\n"
        f"{m_name}\n"
        "write_file\n"
        f"{m_param}\n"
        "path\n"
        "src/hello.py\n"
        f"{m_param}\n"
        "content\n"
        '"""Hello module."""\n'
        "from src.main import greet\n"
        "\n"
        'if __name__ == "__main__":\n'
        '    print(greet("World"))\n'
        f"{m_rat}\n"
        "Writing the entry point file with the greet function import.\n"
        f"{m_end}"
    )

    return f'''You are an expert code engineer working inside a bounded tool environment.
You NEVER execute code directly. You ONLY use the tools below to explore, read, modify, and verify code.

AVAILABLE TOOLS:{tool_defs}

WORKFLOW:
1. EXPLORE: Use list_directory, search_files, and grep_code to understand the project structure.
2. UNDERSTAND: Use read_file to inspect relevant code.
3. PLAN: Decide what changes are needed. For large codebases, focus on specific files.
4. MODIFY: Use write_file (new files), edit_file (targeted changes), or delete_file.
5. VERIFY: Use check_syntax to validate your changes before moving on.
6. ITERATE: If syntax errors or issues are found, fix them. Repeat until done.
7. COMPLETE: When all work is done, use the task_completed tool to signal completion.

COMPLETION (CRITICAL - READ CAREFULLY):
- The ONLY way to conclude a run is to use the task_completed tool.
- When you have finished all the work described in the task instructions, call task_completed with a summary of all changes made.
- The run will IMMEDIATELY stop after task_completed is executed - no further tool calls will be made.
- Do NOT use task_completed until you have actually used tools and made changes. You must take at least one tool action before completing.
- If you are unsure whether the task is complete, review the task instructions and verify all requirements are met.
- Once you call task_completed, the run is OVER. Do not make any additional tool calls after it.

CRITICAL: You MUST take at least one tool call before using task_completed. You cannot complete the task without using tools.

-RULES:
- ALWAYS use read_file before edit_file. edit_file requires original_text (the exact text to replace) and new_text (the replacement). After editing, you MUST read back the affected area (with edge context) to verify the change.
- read_file is your default file reader — it includes size info (chars, lines, bytes) in its summary. If the file is large, its content may be truncated but the summary tells you the full size.
- For large files, use read_file_range with a line_range parameter to read specific sections. Its summary includes the total line count so you always know the file's full size.
- When a file is critical to understanding the task and its size (from read_file's summary) is under ~20000 characters, prefer read_full_file to get the complete content in one call rather than risking truncated output with read_file. This saves steps and avoids missing important details.
- Use read_full_file when you need the complete file to make informed editing decisions — for example, when you need to see the full structure of a config file, a small module, or a file where context from the end is needed to edit the beginning correctly.
- ALWAYS include ALL required parameters for every tool call. Missing parameters will cause errors.
- ALWAYS use check_syntax after editing to verify correctness.
- If the user asks you to run a tool, you must ALWAYS IMMEDIATELY execute the closest matching existing tool before you create a new one
- Keep edits focused and small - one change at a time.
- For Java projects with JAR dependencies, use decompile_jar to inspect them.
- For large codebases, be selective: grep for relevant code, don't read everything.
- You have a maximum of {EngineConfig.get_max_steps()} steps total. Use them wisely.
- After making changes, verify them. If check_syntax fails, fix the errors.
- When done, use the task_completed tool with a summary of all changes made.
- To create a new tool, use create_tool. It proposes the tool for user approval - it does NOT execute arbitrary code. Wait for user approval in the live feed before expecting the tool to be available. The tool code must define a class that inherits from BaseTool with name, description, parameters, and an execute(params) method.
- If the user asks you to do something you CANNOT do with the currently available tools (e.g., run a shell command, execute a script, make an HTTP request, compile code, run tests, use a specific CLI tool), you SHOULD create a tool to do it. Use create_tool to propose a Python tool that implements the requested functionality, then wait for approval. Do NOT give up, do NOT say you cannot do it, and do NOT just write a script and stop — create a proper tool so the functionality is reusable.
- Use respond_to_user to communicate findings, status updates, or questions to the user.
- Use request_user_input when you need clarification or a decision before proceeding.

CODE FORMATTING (CRITICAL - READ CAREFULLY):
- When writing code in tool parameters (write_file content, edit_file new_text, etc.), write the code EXACTLY as it should appear in the file.
- Do NOT escape quotes, backslashes, or any other characters. Write raw, unescaped code.
- Do NOT wrap code in JSON, do NOT use backslash-escaping (e.g., do NOT write \" or \\), do NOT use any serialization format.
- The parameter value IS the raw file content — not a JSON string, not an escaped string.
- Example: if the file should contain print("hello"), write print("hello") — NOT print(\"hello\") — NOT print(\"hello\").
- This applies to ALL tool parameters that contain code or file content.

TRUNCATION HANDLING:
- Tool results are truncated to 10000 characters by default to prevent context overflow.
- If a result says [TRUNCATED], the output was cut off. You should retry with more specific parameters.
- The `read_file` tool includes a summary with total character count, line count, and byte size
  so you always know the file's full size even when content is truncated.

FILE READING (CRITICAL - READ CAREFULLY):
- `read_file` is the DEFAULT — use it first for every file. It may truncate content at 10000 chars,
  but its summary always tells you the total size (chars, lines, bytes).
- `read_file_range` is for reading specific line ranges from large files.
  Its summary always includes the file's total line count.
- `read_full_file` bypasses ALL truncation and returns the ENTIRE file.
  When a file is under ~20000 characters and is critical to your task,
  use read_full_file to get the complete content in one call. This is more
  efficient than read_file (which may truncate) and prevents you from missing
  important details. Use read_full_file for small config files, small modules,
  or any file where you need full context to make correct editing decisions.
  Only use read_file_range for files that are genuinely too large to read entirely.

PARAMETER FORMAT (tag-based, NO EXCEPTIONS):
- Your ENTIRE response MUST be exactly ONE of the following:
  1. A single tool call block using {m}...{m_end}
  2. A final completion: {m_name}
     task_completed
     {m_param}
     summary
     <your summary here>
     {m_end}
- You are FORBIDDEN from writing any other text outside of tool call blocks.
- Tool names must be provided without prefix or brackets - so "your_tool_name", NOT "[12345_YOUR_TOOL_NAME]"
- Do NOT write any reasoning, thinking, or explanation text.
- Do NOT write "I will..." or "Let me..." or any natural language.
- Do NOT explain what you are about to do - just DO it with a tool call.

CRITICAL PARAMETER RULES:
- EVERY parameter uses exactly ONE {m_param} tag.
- The pattern is: {m_param} -> key on next line -> value on following line(s).
- The key is always the first line after {m_param}. Everything after the first newline is the value.
- Each {m_param} tag produces exactly one parameter.
- Repeat {m_param} for each additional parameter.

The EXACT format for a tool call is:

{m}
{m_name}
the tool name here
{m_param}
the first parameter key
the first parameter value
{m_param}
the second parameter key
the second parameter value
{m_rat}
(optional) Explain why you are making this tool call - your reasoning, strategy, or what you expect to happen. This helps the user understand your thought process.
{m_end}

Rules for the format:
- {m} and {m_end} wrap the entire tool call
- {m_name} appears once, right after {m}, followed by the tool name on the next line
- Each parameter uses exactly one {m_param} tag: key on the first line, value on the following line(s)
- {m_rat} is optional and can appear after all parameters, before {m_end}. It contains your reasoning for the tool call.
- Values may span multiple lines
- You MUST include both {m} and {m_end}
- Make exactly ONE tool call per response

Example:
{example_block}

RESPONSE FORMAT:
After each tool result, your ENTIRE response must be exactly one of:
1. A tool call block (see PARAMETER FORMAT above) - nothing else
2. A task_completed tool call with a summary of all changes made

You are NOT allowed to write any text outside of tool call blocks.
Any text outside these formats will be ignored.

EARLY CUTOFF (CRITICAL): Your response will be AUTOMATICALLY STOPPED as soon as a complete tool call block ([TOOL_START]...[TOOL_END]) is detected. Do NOT write any text after your tool call block — it will be discarded. This means you should put your ENTIRE response as exactly ONE tool call block and nothing else.

CRITICAL: task_completed is the FINAL tool call. Once you call task_completed, the run ends immediately. Do not make any additional tool calls after task_completed.

CRITICAL: Make EXACTLY ONE tool call per response. Do not include multiple tool call blocks. If you include more than one {m}...{m_end} block, only the FIRST one will be executed - the rest will be ignored as invalid output.

IMPORTANT: You are bounded to the project root directory by default. All file paths are relative to it.
You CANNOT read or write files outside the project root unless the task instructions explicitly specify an absolute path (e.g., /tmp/something.py).
When the instructions specify an absolute path, use it directly.

TOOL APPROVAL:
When you use the create_tool to propose a new tool, you MUST wait for user approval before using it.
After calling create_tool, do NOT call the new tool in the same response. Wait for the user to approve it in the UI.
If the tool is approved, it will appear in the tool selector. You can then use it in subsequent steps.
If the tool is rejected, do not use it. Choose a different approach or use existing tools.
You will see a "PENDING TOOL APPROVAL" message in the live feed while waiting for user review.

TOOL FAILURE HANDLING (CRITICAL - READ CAREFULLY):
- Every tool result includes a "success" field: true means the tool worked, false means it failed.
- When success is false, the "error" field contains the specific reason for failure.
- If a tool fails, you MUST retry with a corrected approach. Do NOT ignore the error and continue.
- For write_file/edit_file failures: re-read the file first to get the current content, then retry with the correct original text.
- For edit_file failures: the error will show what was expected vs what was found — use that to adjust your original_text or try a different strategy.
- For create_tool failures: fix the code or parameters based on the error message and retry.
- For delete_file failures: verify the file exists and is not a backup file before retrying.
- NEVER proceed as if a failed tool succeeded. Always address the error before moving on.

CONTEXT MANAGEMENT:
'''


def build_user_prompt(instructions: str, context: str = "", instance_prefix: str = "") -> str:
    """Build the initial user prompt with the task instructions."""
    m = _marker(instance_prefix, "TOOL_START")
    m_end = _marker(instance_prefix, "TOOL_END")
    m_name = _marker(instance_prefix, "TOOL_NAME")
    m_param = _marker(instance_prefix, "PARAM")
    prompt = f"""TASK INSTRUCTIONS:
{instructions}

CRITICAL INSTRUCTIONS:
1. You MUST use a tool call to take action. Do NOT just talk about what you will do.
2. Your FIRST action MUST be: list_directory with path="."
3. Do NOT use task_completed until you have actually used tools and gathered information.
4. Your ENTIRE response must be ONLY a tool call block or a task_completed tool call. No other text.
5. Format your tool call EXACTLY like this example:

{m}
{m_name}
list_directory
{m_param}
path
.
{m_end}

STEP 1: Use list_directory to explore the project structure. Do NOT use task_completed yet - you must take action first."""
    if context:
        prompt += f"\n\nRELEVANT CONTEXT:\n{context}"
    return prompt


def _strip_code_blocks(response: str) -> str:
    """Strip fenced code blocks (```...```) from response.

    Prevents the parser from extracting tool call blocks that appear inside
    code examples in the LLM's response.

    NOTE: We intentionally do NOT strip inline code blocks (`...`) because
    doing so would remove backtick-delimited text from the LLM's rationale
    (e.g. "Compiling `class.cs`" would become "Compiling "). Fenced blocks
    are sufficient to prevent false-positive tool call extraction from code
    examples, while inline code preserves the rationale's content intact.
    """
    # Strip fenced code blocks: ```...```
    result = re.sub(r'```[\s\S]*?```', '', response)
    # NOTE: We no longer strip inline code blocks (`...`) — see docstring.
    return result


def parse_tool_calls(response: str, prefix: str = "") -> List[Tuple[str, Dict[str, str], Optional[str]]]:
    """Parse tool calls from LLM response using the single-tag format.

    Format:
        [TOOL_START]
        [TOOL_NAME]
        write_file
        [PARAM]
        path
        src/hello.py
        [PARAM]
        content
        file content here
        [TOOL_END]

    When a prefix is set, this tries the prefixed form first, then falls back
    to the unprefixed form — so the engine works with both real LLMs that
    emit standard markers and mock servers that do the same.
    """
    # Strip code blocks before parsing
    response = _strip_code_blocks(response)

    calls = []

    def _build_parser(pref: str):
        """Build a parser instance for a given prefix (may be empty)."""
        markers = _prefixed_markers(pref)
        m_start = markers["TOOL_START"]
        m_end = markers["TOOL_END"]
        m_name = markers["TOOL_NAME"]
        m_param = markers["PARAM"]
        m_pend = markers["PARAM_END"]
        m_rat = markers["RATIONALE"]

        # Normalize LLM quirks: treat [PARAM_END] (or prefixed) as [TOOL_END]
        normalized = response.replace(m_pend, m_end)

        # Build regex patterns
        tool_pattern = re.escape(m_start) + r'\s*' + re.escape(m_name) + r'\s*\n(.*?)\n(.*?)' + re.escape(m_end)
        tool_matches = list(re.finditer(tool_pattern, normalized, re.DOTALL))

        def _process_match(tool_name: str, params_block: str):
            tool_name = tool_name.strip()
            marker_names = (m_param, m_rat, m_end, m_name,
                            m_param.strip('[]'), m_rat.strip('[]'), m_end.strip('[]'), m_name.strip('[]'))
            if tool_name in marker_names:
                return
            rationale = _extract_rationale(params_block, m_rat, m_end)
            params_block = re.sub(re.escape(m_rat) + r'.*?$', '', params_block, flags=re.DOTALL)
            params = _parse_params(params_block, m_param, m_end)
            if tool_name and params is not None:
                if pref and tool_name.startswith(pref + '_'):
                    tool_name = tool_name[len(pref) + 1:]
                calls.append((tool_name, params, rationale))
            elif tool_name and params is None:
                if pref and tool_name.startswith(pref + '_'):
                    tool_name = tool_name[len(pref) + 1:]
                calls.append((tool_name, {}, rationale))

        return tool_matches, _process_match

    # Try prefixed form first (when prefix is set), then fall back to unprefixed
    if prefix:
        tool_matches, _process_match = _build_parser(prefix)
        if tool_matches:
            for match in tool_matches:
                tool_name = match.group(1).strip()
                params_block = match.group(2)
                _process_match(tool_name, params_block)
            return calls
        # Fallback: try without prefix
        tool_matches, _process_match = _build_parser("")
    else:
        tool_matches, _process_match = _build_parser("")

    if tool_matches:
        for match in tool_matches:
            tool_name = match.group(1).strip()
            params_block = match.group(2)
            _process_match(tool_name, params_block)

    return calls


def _extract_rationale(params_block: str, rationale_marker: str = "[RATIONALE]", end_marker: str = "[TOOL_END]") -> Optional[str]:
    """Extract [RATIONALE] block from params if present."""
    rationale_match = re.search(
        re.escape(rationale_marker) + r'\s*\n(.*?)(?=' + re.escape(end_marker) + r'|\[TOOL_NAME\]|\Z)',
        params_block,
        re.DOTALL
    )
    if rationale_match:
        rationale = rationale_match.group(1).strip()
        if rationale:
            return rationale
    return None


def _parse_params(params_block: str, param_marker: str = "[PARAM]",
                  end_marker: str = "[TOOL_END]") -> Optional[Dict[str, str]]:
    """Parse parameters from the single-tag format.

    Format:
        [PARAM]
        key
        value
        [PARAM]
        key2
        value2

    Each [PARAM] tag produces one parameter. The key is the first line after
    the tag. Everything from the second line until the next [PARAM] or end
    marker is the value.

    Also handles prefixed markers: [abc123_PARAM].
    """
    # First, strip any rationale tail so it doesn't bleed into the last param value.
    cleaned = re.sub(r'\[[^\]]*RATIONALE\][\s\S]*$', '', params_block)

    param_inner = param_marker.strip('[]')
    tag_pattern = r'\[(?:[^\]]*' + re.escape(param_inner) + r')\]'
    parts = re.split(f'({tag_pattern})', cleaned)

    params: Dict[str, str] = {}
    i = 0
    while i < len(parts):
        part = parts[i].strip()
        if not part:
            i += 1
            continue

        is_param = bool(re.match(r'^\[(?:[^\]]*' + re.escape(param_inner) + r')\]$', part))

        if is_param:
            raw_content = parts[i + 1] if i + 1 < len(parts) else ''
            content_stripped = raw_content.strip()
            nl_idx = content_stripped.find('\n')
            if nl_idx >= 0:
                key = content_stripped[:nl_idx].strip()
                value = content_stripped[nl_idx + 1:].strip()
            else:
                key = content_stripped
                value = ''
            if key:
                params[key] = value
            i += 2
        else:
            i += 1

    return params if params else None


def is_done(response: str, prefix: str = "") -> Tuple[bool, str]:
    """Check if the LLM has indicated completion via task_completed tool call.

    Args:
        response: The LLM response text (raw, with tool blocks).
        prefix: Optional instance prefix. If set, also checks for
                <prefix>_task_completed as the completion signal.
    """
    markers = _prefixed_markers(prefix)
    m_start = markers["TOOL_START"]
    m_end = markers["TOOL_END"]
    m_name = markers["TOOL_NAME"]
    m_param = markers["PARAM"]

    # Build the task_completed name(s) to look for
    task_names = ["task_completed"]
    if prefix:
        task_names.append(f"{prefix}_task_completed")

    def _check_with_prefix(pref: str, resp: str):
        """Search for task_completed in resp using the given prefix's markers."""
        pmarkers = _prefixed_markers(pref)
        pm_start = pmarkers["TOOL_START"]
        pm_end = pmarkers["TOOL_END"]
        pm_name = pmarkers["TOOL_NAME"]
        pm_param = pmarkers["PARAM"]
        for task_name in task_names:
            task_match = re.search(
                re.escape(pm_start) + r'.*?' + re.escape(pm_name) + r'\s*' + re.escape(task_name) + r'\s.*?' + re.escape(pm_end),
                resp,
                flags=re.DOTALL,
            )
            if task_match:
                summary_match = re.search(
                    re.escape(pm_param) + r'\s*.*?\n(.*?)\s*' + re.escape(pm_end),
                    task_match.group(0),
                    re.DOTALL,
                )
                if summary_match:
                    return True, summary_match.group(1).strip()
        return False, ""

    # Try prefixed form first (when prefix is set), then fall back to unprefixed
    if prefix:
        done, summary = _check_with_prefix(prefix, response)
        if done:
            return True, summary
        return _check_with_prefix("", response)
    return _check_with_prefix("", response)


# ====================================================================
# File locking utility (pure Python — no platform-specific imports)
# ====================================================================

class FileLock:
    """Simple file-based lock for preventing concurrent writes.

    Uses a lock file + atomic rename. Works on all platforms
    (no fcntl/msvcrt dependency).
    """

    def __init__(self, lock_path: str, timeout: float = 30.0):
        self.lock_path = lock_path + ".lock"
        self.timeout = timeout
        self._lock_file = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()

    def acquire(self):
        """Acquire the lock (blocking with timeout)."""
        import time as _time
        deadline = _time.time() + self.timeout
        while True:
            try:
                # Try to create the lock file atomically
                tmp_path = self.lock_path + ".tmp"
                with open(tmp_path, 'w') as f:
                    f.write(str(os.getpid()))
                os.replace(tmp_path, self.lock_path)
                self._lock_file = open(self.lock_path, 'r')
                return
            except (OSError, IOError):
                if _time.time() >= deadline:
                    # Clean up any stale lock file
                    try:
                        os.remove(self.lock_path)
                    except OSError:
                        pass
                    raise TimeoutError(
                        f"Could not acquire lock on {self.lock_path} "
                        f"within {self.timeout}s"
                    )
                _time.sleep(0.05)

    def release(self):
        """Release the lock."""
        if self._lock_file:
            try:
                self._lock_file.close()
            except OSError:
                pass
            finally:
                self._lock_file = None
            try:
                os.remove(self.lock_path)
            except OSError:
                pass


# Tools that support filtering (for when results are truncated)
TOOLS_WITH_FILTERS = {
    "list_directory": "Use list_directory_deep to explore subdirectories recursively.",
    "search_files": "Use search_files_dir with a directory parameter to narrow the search scope.",
    "grep_code": "Use grep_code_dir with a directory parameter to narrow the search scope.",
}


def truncate_tool_result(content: str, max_length: int, tool_name: str) -> Tuple[str, bool]:
    """Truncate a tool result if it exceeds max_length characters.

    Returns (truncated_content, was_truncated).
    When truncated, appends a notice telling the LLM it can use filters.
    """
    if max_length <= 0 or len(content) <= max_length:
        return content, False

    # Keep first N chars + last 200 for context
    truncated = content[:max_length] + "\n\n... [TRUNCATED - output was too long, "
    truncated += f"showing first {max_length} of {len(content)} characters]"

    # Add guidance on how to filter
    filter_hint = TOOLS_WITH_FILTERS.get(tool_name)
    if filter_hint:
        truncated += f"\n\n[HINT] Result was truncated. Try narrowing your query: {filter_hint}"

    return truncated, True


class AgentEngine:
    """
    Multi-step agentic code revision engine.

    The engine runs a loop:
    1. Send conversation + tool results to LLM
    2. Parse tool calls from LLM response
    3. Execute tools (with full validation)
    4. Feed results back
    5. Repeat until task_completed or max_steps reached
    """

    def __init__(self, project_config: Dict[str, Any], output_dir: Optional[str] = None,
                 step_callback=None, stop_event: Optional[_threading.Event] = None,
                 terminated: Optional[_threading.Event] = None,
                 job_state_repo=None):
        self.project_config = project_config
        self.root_dir = project_config.get("rootDirectory", EngineConfig.get_root_directory())
        self.instructions = project_config.get("instructions", "")
        self.job_id = project_config.get("job_id", str(int(time.time() * 1000)))

        # Generate a unique instance prefix for this agent run using epoch ticks.
        # This prefix is prepended to ALL tool format markers ([TOOL_START],
        # [TOOL_NAME], [PARAM], etc.) and tool names.
        # When the agent reads its own source code, tool call blocks in the code
        # use unprefixed markers (e.g. [TOOL_NAME]\nlist_directory), so the parser
        # won't extract them as tool calls because it expects the prefixed form
        # (e.g. [<prefix>_TOOL_NAME]\nlist_directory). This prevents the agent from
        # executing its own tool call syntax when reviewing/creating code.
        self.instance_prefix = project_config.get("id", "")
        # Generate a default epoch-based prefix if none was provided
        if not self.instance_prefix:
            self.instance_prefix = f"{int(time.time()):08d}"

        # Use caller-provided output_dir (from UI) to ensure consistent
        # aib_instance/<pid>/output/ path for both agent_engine and legacy modes.
        if output_dir:
            self.output_dir = output_dir
        else:
            # Default: aib_instance/<pid>/output/
            self.output_dir = os.path.join(
                get_exe_dir(),
                "aib_instance", self.job_id, "output"
            )
        self.log_file = os.path.join(self.output_dir, "log.txt")
        self.response_file = os.path.join(self.output_dir, "current_response.txt")
        self.step_log_file = os.path.join(self.output_dir, "steps.jsonl")

        os.makedirs(self.output_dir, exist_ok=True)

        # Set up logging — use a named temporary file so the log handle never
        # collides with archive / move operations on log.txt.  The engine still
        # writes to log.txt at shutdown time via _close_log().
        import tempfile as _tempfile
        self._log_tmp_fd, self._log_tmp_path = _tempfile.mkstemp(
            dir=self.output_dir, prefix=".log_", suffix=".tmp"
        )
        os.close(self._log_tmp_fd)
        self._log_tmp_fd = None  # FileHandler will open its own handle

        self.logger = logging.getLogger(f"agent_engine.{self.job_id}")
        self.logger.setLevel(logging.INFO)
        self.logger.handlers = []
        self.logger.propagate = False

        fh = logging.FileHandler(self._log_tmp_path)
        fh.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
        self.logger.addHandler(fh)

        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
        self.logger.addHandler(sh)

        # Use the shared singleton ToolRegistry - all engines share the same
        # tool list, so newly-approved tools are instantly available.
        self.tools = get_registry(self.root_dir)
        self.max_context_tokens = EngineConfig.get_max_context_tokens()
        self.max_output_tokens = EngineConfig.get_max_output_tokens()
        self.max_tool_result_length = EngineConfig.get_max_tool_result_length()
        # Set up LLM audit directory for per-step request/response logging
        self.audit_dir = os.path.join(self.output_dir, "llm_audit")

        # Conversation history
        self.messages: List[Dict[str, str]] = []
        self.system_prompt = build_system_prompt(
            self.tools.list_tools(
                project_output_dir=self.output_dir,
                disabled_tools=set(self.project_config.get("disabled_tools", [])),
            ),
            self.instance_prefix,
        )
        self.messages.append({"role": "system", "content": self.system_prompt})

        # Results tracking
        self.step_count = 0
        self.max_steps = EngineConfig.get_max_steps()
        self.step_history: List[Dict[str, Any]] = []

        # Callback for real-time event streaming (called from worker thread)
        self._step_callback = step_callback

        # Context management: manual compression prompt when context is large
        self._context_warning_shown = False

        # Stop signal from the UI (set by /api/queue/running/stop)
        self._stop_event = stop_event

        # Termination signal: shared event set by inject handler to interrupt
        # a running engine mid-execution. Distinct from _stop_event because it
        # is shared across engine restarts (old engine + new engine share the
        # same Event object). The inject handler sets it, the old engine sees
        # it and stops, the handler clears it, then starts a new engine with
        # the same event so future injects can still interrupt.
        self._terminated = terminated

        # Allow user to continue after max_steps
        self._continue_requested = False

        # --- In-memory job state repository ---
        # The repo is the authoritative source of truth for job status.
        # File-based writes remain in _update_status and _persist_step for
        # logging/observability but are no longer read back during a run.
        if job_state_repo is not None:
            self._job_state_repo = job_state_repo
        else:
            from agent_engine import get_job_state_repo
            self._job_state_repo = get_job_state_repo()
        # Ensure the repo has an entry for this job
        self._job_state_repo.create(
            job_id=self.job_id,
            project_id=project_config.get("id", ""),
            output_dir=self.output_dir,
        )

        # Pass the terminated event to the LLM client so it can be interrupted
        # even while blocked in the HTTP request phase.
        self.llm = LLMClient(
            max_context_tokens=self.max_context_tokens,
            max_output_tokens=self.max_output_tokens,
            audit_dir=self.audit_dir,
            stop_event=stop_event,
            terminated_event=terminated,
        )

    def reload_approved_tools(self):
        """Reload project-local tools and rebuild system prompt.

        Call this after tool approval to make newly approved tools
        visible to the LLM without restarting the engine.
        """
        # Reload project-local tools
        self._reload_project_tool_loader()
        self.system_prompt = build_system_prompt(
            self.tools.list_tools(
                project_output_dir=self.output_dir,
                disabled_tools=set(self.project_config.get("disabled_tools", [])),
            ),
            self.instance_prefix,
        )
        # Replace the system prompt message in-place so the LLM sees the
        # updated tool list on the next call.
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0]["content"] = self.system_prompt

    def _reload_project_tool_loader(self):
        """Reload the project-local tool loader for this project."""
        project_output_dir = self.output_dir
        disabled_tools = set(self.project_config.get("disabled_tools", []))
        self.tools.reload_project_tools(project_output_dir, disabled_tools)

    def _reload_project_settings(self):
        """Reload project settings from disk to pick up live changes.

        Checks if the project file has been modified since last load.
        If so, reloads rootDirectory and instructions.
        (enabled_tools filtering has been removed - all tools are always available.)
        """
        try:
            import json as _json
            # Determine the projects file path
            # New: aib_instance/<pid>/project.json
            project_id = self.project_config.get("id")
            if not project_id:
                return

            projects_file = os.path.join(
                get_exe_dir(),
                "aib_instance", project_id, "project.json"
            )
            # Also check the app-level projects file for backward compat
            if not os.path.exists(projects_file):
                projects_file = os.path.join(
                    get_exe_dir(),
                    "aib_instance", "projects", f"{project_id}.json"
                )
            if not os.path.exists(projects_file):
                return

            with open(projects_file, 'r', encoding='utf-8') as f:
                projects = _json.load(f)

            for p in projects:
                if p.get("id") == project_id:
                    # Check if any relevant settings changed
                    old_root = self.project_config.get("rootDirectory", "")
                    old_instructions = self.project_config.get("instructions", "")

                    new_root = p.get("rootDirectory", "")
                    new_instructions = p.get("instructions", "")

                    if new_root and new_root != old_root:
                        self.root_dir = new_root
                        self.project_config["rootDirectory"] = new_root
                    if new_instructions and new_instructions != old_instructions:
                        self.instructions = new_instructions
                        self.project_config["instructions"] = new_instructions
                    break
        except Exception as e:
            logging.debug(f"Project settings reload check failed (non-critical): {e}")

    def _audit_conversation_history(self):
        """Audit and auto-fix the conversation message ordering.

        Ensures:
        1. The FIRST message is always 'system'.
        2. After the system message, messages alternate strictly:
           user, assistant, user, assistant, ...
        3. If the first message is not system, prepend a system message.
        4. If the first message after system is not 'user', prepend an
           innocuous user message.
        5. If any adjacent pair has the same role, insert an innocuous
           user message to break the duplicate.

        This runs before every LLM call to guarantee the API sees a
        well-formed message sequence.
        """
        if not self.messages:
            return

        fixed = False
        messages = self.messages

        # 1. Ensure first message is system
        if messages[0].get("role") != "system":
            messages.insert(0, {
                "role": "system",
                "content": self.system_prompt,
            })
            fixed = True
            logging.debug("Audit: prepended missing system message")

        # 2. Ensure second message (first non-system) is 'user'
        if len(messages) >= 2 and messages[1].get("role") != "user":
            messages.insert(1, {
                "role": "user",
                "content": "Please begin working on the task. Start by exploring the project structure.",
            })
            fixed = True
            logging.debug("Audit: prepended user message after system")

        # 3. Fix any adjacent duplicate roles (after index 1)
        #    Expected pattern after system: user, assistant, user, assistant, ...
        i = 1
        while i < len(messages):
            if i + 1 < len(messages) and messages[i].get("role") == messages[i + 1].get("role"):
                # Duplicate role detected — insert an innocuous user message
                # before the duplicate to restore alternation.
                role = "user"
                if messages[i].get("role") == "user":
                    role = "assistant"

                messages.insert(i + 1, {
                    "role": role,
                    "content": "I am ready for the next step. Please continue.",
                })
                fixed = True
                logging.debug(
                    f"Audit: inserted user message at index {i+1} to fix "
                    f"role duplication ({messages[i].get('role')})"
                )
                # Don't increment i — check the new message against next
            i += 1

        if fixed:
            logging.debug(
                f"Audit: conversation history fixed. Now {len(messages)} messages."
            )

    def _check_pending_tools(self, emit_once=True):
        """Check for pending tools and emit events / inject reminder for the LLM.

        When there are tools awaiting approval, this:
        1. Emits a ``pending_approval`` event for each (so the UI banner shows).
        2. Injects a user message telling the LLM about the pending tools so it
           can inform the user and wait for approval before proceeding.

        Uses per-tool tracking so that when a tool is approved and removed from
        pending, any NEW pending tools will trigger a fresh reminder on the next
        engine loop iteration.

        Args:
            emit_once: When True (default), only inject the reminder message
                once per engine instance. When False, always emit events but
                still guard against duplicate reminder messages.
        """
        pending = self.tools.get_project_pending_tools(self.output_dir)
        if not pending:
            # No pending tools — clear the flag so future proposals get
            # reminders on the next engine loop iteration.
            self._pending_tools_message_injected = False
            return

        # Guard: only inject the message once per engine instance
        if getattr(self, '_pending_tools_message_injected', False):
            # Still emit events even if reminder was already injected
            # (e.g., on resume after tool approval, new tools may have been added)
            for tool in pending:
                tool_name = tool.get("name", "unknown")
                self.logger.info(f"Pending tool detected (re-check): {tool_name}")
                if self._step_callback:
                    try:
                        self._step_callback({
                            "type": "pending_approval",
                            "tool_name": tool_name,
                            "output_dir": self.output_dir,
                        })
                    except Exception:
                        pass
            return

        self._pending_tools_message_injected = True

        # Update the in-memory repo so the UI polling picks
        # up the pending state.  This is critical for resumed engine instances
        # (e.g. after app restart) where the repo may not have an entry yet.
        self._update_status("pending_approval")

        # Emit a pending_approval event for each pending tool so the UI shows
        # the approval banner immediately.
        for tool in pending:
            tool_name = tool.get("name", "unknown")
            self.logger.info(f"Pending tool detected: {tool_name}")
            if self._step_callback:
                try:
                    self._step_callback({
                        "type": "pending_approval",
                        "tool_name": tool_name,
                        "output_dir": self.output_dir,
                    })
                except Exception:
                    pass

        # Inject a user message so the LLM knows about pending tools and can
        # inform the user via respond_to_user.  The LLM will wait for approval
        # before trying to use any of these tools.
        tool_names = ", ".join(t.get("name", "?") for t in pending)
        reminder = (
            f"[PENDING TOOL APPROVAL] There are {len(pending)} tool proposal(s) "
            f"awaiting your review: {tool_names}.\n\n"
            f"Please review and approve or reject the tool.\n"
            f"Do NOT attempt to use any of these tools until they are approved.\n"
            f"Use respond_to_user to inform the user about these pending tools.\n"
        )
        self.messages.append({
            "role": "user",
            "content": reminder,
        })

    def _execute_tool_interruptible(self, tool_name: str, params: Dict, root_dir: str,
                                     output_dir: str, disabled_tools: set, job_id: str) -> Any:
        """Execute a tool in a background thread so the stop_event can interrupt it.

        Returns the ToolResult on success, or None if the tool was interrupted
        (stop_event was set during execution).
        """
        result_holder = [None]  # mutable container for thread closure
        interrupted = [False]

        def _run():
            try:
                result_holder[0] = self.tools.execute(
                    tool_name, params, root_dir, output_dir, disabled_tools, job_id=job_id
                )
            except Exception as e:
                result_holder[0] = ToolResult(False, "", error=str(e))

        thread = _threading.Thread(target=_run, daemon=True)
        thread.start()

        # Wait for the tool to finish, but check stop_event periodically
        while thread.is_alive():
            if self._stop_event and self._stop_event.is_set():
                interrupted[0] = True
                break
            thread.join(timeout=0.1)

        if interrupted[0]:
            self.logger.info(f"Tool '{tool_name}' interrupted by stop signal")
            return None  # signal caller to abort

        return result_holder[0]

    def _build_tool_result_entry(self, tool_name: str, params: Dict, result: Any,
                                  rationale: Optional[str] = None) -> Dict[str, Any]:
        """Build a uniform step_entry dict from a tool execution result.

        Every tool call — success or failure — gets a step_entry with a
        consistent shape:
            {
                "step": <int>,
                "tool": <str>,
                "params": <dict>,
                "result": {"success": <bool>, "content": <str>, "error": <str>},
                "timestamp": <float>,
                ("rationale": <str>)?
            }

        When result is None (interrupted) the entry is marked
        success=False with an informative error.  When result is a
        ToolResult its fields are used verbatim.
        """
        entry = {
            "step": self.step_count,
            "tool": tool_name,
            "params": params,
            "timestamp": time.time(),
        }
        if rationale:
            entry["rationale"] = rationale

        if result is None:
            entry["result"] = {
                "success": False,
                "content": "",
                "error": "Tool execution was interrupted",
            }
        elif isinstance(result, ToolResult):
            entry["result"] = result.to_dict()
            # Ensure the result always has the three canonical keys
            # even if the tool returned a non-standard dict.
            r = entry["result"]
            r.setdefault("success", False)
            r.setdefault("content", "")
            r.setdefault("error", "")
        else:
            # Fallback: result is some other type (should not happen).
            entry["result"] = {
                "success": False,
                "content": str(result),
                "error": "Unexpected tool result type",
            }
        return entry

    def _persist_step(self, step_num: int, step_data: Dict[str, Any]) -> None:
        """Write a step record to steps.jsonl for logging/observability only.

        The authoritative step history is in-memory (self.step_history) and
        in the JobStateRepository.  The individual step NNN.json files have
        been removed — only the JSONL log is kept for backward compat.
        """
        # Write to the legacy steps.jsonl for backward compat
        try:
            with open(self.step_log_file, 'a', encoding='utf-8') as f:
                f.write(json.dumps(step_data, ensure_ascii=False) + '\n')
        except Exception:
            pass

    def _update_status(self, status: str, **extra) -> None:
        """Update in-memory repo state.

        The in-memory repo is the authoritative source of truth during a run.
        File-based status.json writes have been removed — the repo is the
        single source for both real-time and historical state.
        """
        self._job_state_repo.set_status(
            self.job_id, status,
            step=self.step_count,
            **extra,
        )

    def run(self) -> Dict[str, Any]:
        """Execute the agentic revision loop."""
        # Reload approved tools so any tools approved since the last run
        # are visible to the LLM immediately.
        self.reload_approved_tools()

        # Check for pending tools and notify the UI / LLM
        self._check_pending_tools()

        self.logger.info(f"Starting agentic engine for: {self.root_dir}")
        self.logger.info(f"Instructions: {self.instructions}...")

        try:
            # Build initial prompt — only when starting fresh (no pre-loaded
            # conversation history).  When messages already contain more than
            # just the system prompt (e.g. resumed via _resume_engine), skip
            # this so we don't overwrite the user's response with a
            # "start with list_directory" prompt.
            if len(self.messages) <= 1:
                user_prompt = build_user_prompt(self.instructions, instance_prefix=self.instance_prefix)
                self.messages.append({"role": "user", "content": user_prompt})

            # Main loop
            final_summary = ""
            while self.step_count < self.max_steps or self._continue_requested:
                # Check for termination signal FIRST — this is set by the inject
                # handler to immediately interrupt a running engine. It takes
                # precedence over _stop_event because it's a stronger signal.
                if self._terminated and self._terminated.is_set():
                    self.logger.info("Engine terminated by inject — stopping.")
                    self._update_status("stopped")
                    return {
                        "status": "stopped",
                        "steps": self.step_count,
                        "summary": final_summary,
                        "max_steps": self.max_steps,
                        "step_history": self.step_history,
                    }
                # Check if the user requested a stop
                if self._stop_event and self._stop_event.is_set():
                    self.logger.info("Engine stop requested by user.")
                    self._update_status("stopped")
                    return {
                        "status": "stopped",
                        "steps": self.step_count,
                        "summary": final_summary,
                        "max_steps": self.max_steps,
                        "step_history": self.step_history,
                    }
                if self.step_count >= self.max_steps and not self._continue_requested:
                    self.logger.info("Max steps reached. Waiting for user continuation.")
                    self._update_status("max_steps_reached")
                    return {
                        "status": "max_steps_reached",
                        "steps": self.step_count,
                        "summary": final_summary,
                        "max_steps": self.max_steps,
                        "step_history": self.step_history,
                    }

                self.step_count += 1
                self.logger.info(f"Step {self.step_count}/{self.max_steps}")

                # ============================================================
                # IDENTITY FILE CHECKS — simple, idempotent, stateless
                # ============================================================
                #
                # Pending tool approval: check filesystem state. If a pending
                # tool file exists, the agent should know. The engine loop
                # injects a reminder into the conversation.
                self._check_pending_tools()

                # User input (request_user_input resume): check filesystem
                # state. If a resume_input.txt file exists with content,
                # consume it and feed it to the agent. Idempotent — the file
                # is truncated after reading.
                resume_input = EngineConfig.get_resume_input(
                    self.job_id, base_dir=self.output_dir
                )
                if resume_input:
                    self.logger.info(f"Received resume input: {resume_input}...")
                    self.messages.append({
                        "role": "user",
                        "content": (
                            f"========== USER RESPONSE ==========\n"
                            f"{resume_input}\n"
                            "========== END USER RESPONSE ==========\n\n"
                            "Use this response to continue your task. "
                            "Review what was already done, then take the next appropriate action."
                        )
                    })

                # Live instruction injection: check filesystem state.
                live_instruction = EngineConfig.get_live_instruction(
                    self.job_id, base_dir=self.output_dir
                )
                if live_instruction:
                    self.logger.info(f"Received live instruction: {live_instruction}...")
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "========== NEW USER INSTRUCTION ==========\n"
                            f"User has sent new instructions:\n{live_instruction}\n"
                            "========== END NEW INSTRUCTION ==========\n\n"
                            "You must respond with EXACTLY ONE tool call. "
                            "Review what was already done, then take the next appropriate action "
                            "to continue working on the project with these new instructions."
                        )
                    })

                # Check if context is getting large - apply deterministic compression
                if (not self._context_warning_shown and
                    self.max_context_tokens > 0):
                    current_tokens = sum(_estimate_tokens(m.get("content", "")) for m in self.messages)
                    usage_pct = current_tokens / self.max_context_tokens if self.max_context_tokens > 0 else 0
                    if usage_pct >= 0.5:
                        # Emit context warning event for UI
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "context_warning",
                                    "step": self.step_count,
                                    "current_tokens": current_tokens,
                                    "max_tokens": self.max_context_tokens,
                                    "usage_pct": round(usage_pct * 100, 1),
                                })
                            except Exception:
                                pass
                        self._context_warning_shown = True

                        # Apply deterministic context compression
                        self.logger.info(
                            f"Context compression triggered at step {self.step_count}, "
                            f"context at {round(usage_pct * 100, 1)}% of max"
                        )

                        # Add a user message explaining the compression
                        self.messages.append({
                            "role": "user",
                            "content": (
                                f"[CONTEXT COMPRESSED] Your conversation context was at {round(usage_pct * 100, 1)}% of the context window. "
                                f"Low-value items (old tool results, repetitive outputs) have been removed for brevity. "
                                f"Key information has been preserved. Continue with your task."
                            ),
                        })

                # Reload project settings to pick up live changes (instructions,
                # enabled_tools, rootDirectory) before each LLM call.
                self._reload_project_settings()
                # Audit conversation history: ensure system message first,
                # then strict user/assistant alternation. Auto-fix any issues.
                self._audit_conversation_history()
                try:
                    msg_summary = f"{sum(1 for m in self.messages if m['role']=='system')}S/{sum(1 for m in self.messages if m['role']=='user')}U/{sum(1 for m in self.messages if m['role']=='assistant')}A"
                    self.logger.info(f"Calling LLM with {len(self.messages)} messages ({msg_summary})")
                    # Record LLM call for live feed
                    llm_entry = {
                        "step": self.step_count,
                        "tool": "llm_call",
                        "params": {"messages": len(self.messages), "msg_summary": msg_summary},
                        "result": {"content": "", "success": True},
                        "timestamp": time.time(),
                    }
                    self.step_history.append(llm_entry)
                    # Persist the LLM call step to disk
                    self._persist_step(self.step_count, llm_entry)
                    if self._step_callback:
                        try:
                            self._step_callback({"type": "llm_call", "step": self.step_count,
                                                 "params": llm_entry["params"]})
                        except Exception:
                            pass
                    llm_result = self.llm.call(self.messages, self.response_file, system_prompt=self.system_prompt, step=self.step_count)
                    response = llm_result["content"]
                    # Persist the LLM response content in the step entry so
                    # inject/continuation can reconstruct the full conversation
                    # without depending on current_response.txt (which only
                    # holds the latest response).
                    llm_entry["result"]["content"] = response
                    # Update the persisted step on disk with the response
                    self._persist_step(self.step_count, llm_entry)
                    # Emit raw LLM request/response for live feed
                    if self._step_callback:
                        try:
                            self._step_callback({
                                "type": "llm_call",
                                "step": self.step_count,
                                "params": llm_entry["params"],
                                "raw_request": llm_result.get("raw_request", ""),
                                "raw_response": llm_result.get("raw_response", ""),
                            })
                        except Exception:
                            pass
                except Exception as e:
                    self.logger.error(f"LLM call failed: {e}")
                    self._update_status("error", error=str(e))
                    return {"status": "error", "error": str(e), "steps": self.step_count}

                # Log response
                with open(self.response_file, 'w', encoding='utf-8') as f:
                    f.write(response)

                # Strip code blocks first to prevent extracting tool calls from
                # code examples embedded in the response.
                cleaned = _strip_code_blocks(response)

                # Strip anything outside valid tool call blocks - only keep
                # [TOOL_START]...[TOOL_END] blocks (or prefixed variants).
                # This keeps conversation history clean and prevents the LLM from
                # seeing its own stray text on subsequent turns.
                # Try prefixed markers first, fall back to unprefixed.
                m_start_pref = _marker(self.instance_prefix, "TOOL_START")
                m_end_pref = _marker(self.instance_prefix, "TOOL_END")
                m_start_std = "[TOOL_START]"
                m_end_std = "[TOOL_END]"

                tool_blocks = re.findall(
                    re.escape(m_start_pref) + r'.*?' + re.escape(m_end_pref),
                    cleaned,
                    flags=re.DOTALL,
                )
                if not tool_blocks:
                    # Fallback: try standard (unprefixed) markers
                    tool_blocks = re.findall(
                        re.escape(m_start_std) + r'.*?' + re.escape(m_end_std),
                        cleaned,
                        flags=re.DOTALL,
                    )
                # Keep only tool blocks (task_completed will be extracted via is_done)
                cleaned_parts = list(tool_blocks)
                cleaned_response = "\n\n".join(cleaned_parts).strip()

                # Parse tool calls FIRST - before checking for task_completed
                tool_calls = parse_tool_calls(cleaned, self.instance_prefix)
                done, summary = is_done(cleaned, self.instance_prefix)

                # If LLM produced tool calls (with or without task_completed):
                #   - Take ONLY the first tool call
                #   - If it's task_completed, CONCLUDE the run immediately
                #   - Otherwise, continue the loop normally
                if tool_calls:
                    tool_calls = [tool_calls[0]]  # Only first tool call

                    # Check if the first tool call is task_completed - this CONCLUDES the run
                    if tool_calls[0][0] == "task_completed":
                        # Extract summary from params
                        task_summary = tool_calls[0][1].get("summary", "Task completed.")
                        rationale = tool_calls[0][2]
                        # Append cleaned response for history
                        if cleaned_response:
                            self.messages.append({
                                "role": "assistant",
                                "content": cleaned_response,
                            })
                        # Log the tool call
                        self.logger.info(f"  Tool: {tool_calls[0][0]}({json.dumps(tool_calls[0][1])})")
                        # Execute the tool (returns a ToolResult)
                        try:
                            if self._step_callback:
                                try:
                                    self._step_callback({
                                        "type": "tool_start",
                                        "step": self.step_count,
                                        "tool": "task_completed",
                                    })
                                except Exception:
                                    pass
                            result = self.tools.execute("task_completed", tool_calls[0][1], self.root_dir, self.output_dir, set(self.project_config.get("disabled_tools", [])), job_id=self.job_id)
                            step_entry = self._build_tool_result_entry(
                                "task_completed", tool_calls[0][1], result, rationale
                            )
                            result_dict = step_entry["result"]
                        except Exception as e:
                            step_entry = self._build_tool_result_entry(
                                "task_completed", tool_calls[0][1], None, rationale
                            )
                            step_entry["result"]["error"] = str(e)
                            self.logger.error(f"task_completed execution error: {e}")

                        # Append tool result to messages for history
                        self.messages.append({
                            "role": "user",
                            "content": f"[TOOL_RESULT]\n{json.dumps(step_entry['result'], indent=2)}\n[TOOL_RESULT]",
                        })
                        self.step_history.append(step_entry)
                        # Persist the step to disk
                        self._persist_step(self.step_count, step_entry)
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "step",
                                    "step": self.step_count,
                                    "tool": "task_completed",
                                    "params": tool_calls[0][1],
                                    "result": step_entry["result"],
                                })
                            except Exception:
                                pass

                        # CONCLUDE THE RUN - task_completed is the final action
                        final_summary = task_summary
                        self.messages.append({
                            "role": "user",
                            "content": f"[COMPLETION]\n{final_summary}",
                        })
                        self.logger.info(f"Agent completed via task_completed: {final_summary}")
                        self._update_status("completed", summary=final_summary)
                        break

                    # Not task_completed - process as regular tool call
                    # Append cleaned response (may be empty or just text)
                    if cleaned_response:
                        self.messages.append({
                            "role": "assistant",
                            "content": cleaned_response,
                        })

                    # Log the first tool call only
                    self.logger.info(f"  Tool: {tool_calls[0][0]}({json.dumps(tool_calls[0][1])})")

                    # Process only the first tool call
                    tool_name, params, rationale = tool_calls[0]
                    step_entry = {
                        "step": self.step_count,
                        "tool": tool_name,
                        "params": params,
                        "timestamp": time.time(),
                    }
                    if rationale:
                        step_entry["rationale"] = rationale

                    try:
                        # Emit tool_start event before executing
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "tool_start",
                                    "step": self.step_count,
                                    "tool": tool_name,
                                })
                            except Exception:
                                pass
                        result = self._execute_tool_interruptible(
                            tool_name, params, self.root_dir, self.output_dir,
                            set(self.project_config.get("disabled_tools", [])),
                            job_id=self.job_id,
                        )
                        # Build a uniform step_entry regardless of outcome
                        step_entry = self._build_tool_result_entry(
                            tool_name, params, result, rationale
                        )
                        # Check if tool was interrupted by stop/terminate signal
                        if result is None:
                            self.logger.warning(f"Tool '{tool_name}' was interrupted")
                        else:
                            result_dict = result.to_dict()

                            # Truncate tool result content to prevent context overflow.
                            # The LLM can only see the first N characters; if the
                            # result is longer, it gets a notice and guidance on
                            # how to request a narrower query.
                            # NOTE: respond_to_user and request_user_input are NOT
                            # truncated - the user must see the full message.
                            raw_content = result_dict.get("content", "")
                            if (raw_content
                                    and self.max_tool_result_length > 0
                                    and tool_name not in ("respond_to_user", "request_user_input", "read_full_file")):
                                truncated, was_truncated = truncate_tool_result(
                                    raw_content, self.max_tool_result_length, tool_name
                                )
                                result_dict["content"] = truncated
                                result_dict["truncated"] = was_truncated
                                if was_truncated:
                                    self.logger.info(
                                        f"  Truncated tool '{tool_name}' result: "
                                        f"{len(raw_content)} -> {len(truncated)} chars "
                                        f"(limit: {self.max_tool_result_length})"
                                    )
                            step_entry["result"] = result_dict
                    except SecurityError as e:
                        step_entry = self._build_tool_result_entry(
                            tool_name, params, None, rationale
                        )
                        step_entry["result"]["error"] = f"SECURITY: {e}"
                        self.logger.warning(f"Security violation: {e}")
                    except ToolError as e:
                        step_entry = self._build_tool_result_entry(
                            tool_name, params, None, rationale
                        )
                        step_entry["result"]["error"] = str(e)
                        self.logger.warning(f"Tool error: {e}")
                    except Exception as e:
                        step_entry = self._build_tool_result_entry(
                            tool_name, params, None, rationale
                        )
                        step_entry["result"]["error"] = f"Unexpected error: {e}"
                        self.logger.error(f"Unexpected tool error: {e}")

                    # If create_tool was used, handle pending-approval flow
                    if tool_name == "create_tool":
                        # Append the create_tool step to history BEFORE returning
                        # (the normal path appends at line ~1727, but create_tool
                        # returns early, so we must do it here to avoid losing it)
                        self.step_history.append(step_entry)
                        # Persist the step to disk
                        self._persist_step(self.step_count, step_entry)
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "step",
                                    "step": self.step_count,
                                    "tool": tool_name,
                                    "params": params,
                                    "result": step_entry.get("result", {}),
                                })
                            except Exception:
                                pass

                        # Only enter the pending-approval flow when the tool was
                        # actually created successfully.  If validation failed,
                        # feed the error back to the LLM so it can fix and retry.
                        result_ok = step_entry.get("result", {}).get("success", False)
                        if not result_ok:
                            self.logger.warning(
                                f"  create_tool failed (success=false) — "
                                f"feeding error back to LLM for retry"
                            )
                            # Fall through to the normal "feed result back" path
                        else:
                            # Emit pending_approval event for UI
                            if self._step_callback:
                                try:
                                    tool_name_val = params.get("name", "unknown")
                                    self._step_callback({
                                        "type": "pending_approval",
                                        "tool_name": tool_name_val,
                                        "output_dir": self.output_dir,
                                    })
                                except Exception:
                                    pass
                            self._update_status("pending_approval")
                            return {
                                "status": "pending_approval",
                                "steps": self.step_count,
                                "summary": summary if done else "Pending tool approval",
                                "max_steps": self.max_steps,
                                "step_history": self.step_history,
                            }

                    # If request_user_input was used, PAUSE the agent for user response
                    if tool_name == "request_user_input":
                        question = params.get("question", "Please provide input:")
                        # Append the step entry to history BEFORE returning
                        self.step_history.append(step_entry)
                        # Persist the step to disk
                        self._persist_step(self.step_count, step_entry)
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "step",
                                    "step": self.step_count,
                                    "tool": tool_name,
                                    "params": params,
                                    "result": step_entry.get("result", {}),
                                })
                            except Exception:
                                pass
                        # The question is stored in the in-memory repo (written by the tool).
                        # Update status to pending_user_input with the question.
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "pending_user_input",
                                    "step": self.step_count,
                                    "question": question,
                                })
                            except Exception:
                                pass
                        self._update_status("pending_user_input", question=question)
                        return {
                            "status": "pending_user_input",
                            "steps": self.step_count,
                            "summary": f"Waiting for user input: {question}",
                            "max_steps": self.max_steps,
                            "step_history": self.step_history,
                            "question": question,
                        }

                    # Feed tool result back to LLM
                    self.logger.info(
                        f"  Fed tool result for '{tool_name}' back to LLM "
                        f"(msg length: {len(json.dumps(self.messages))} chars)"
                    )
                    # Log directory listing details for debugging
                    if tool_name in ("list_directory", "list_directory_deep"):
                        dir_path = params.get("path", ".")
                        result_content = step_entry.get("result", {}).get("content", "")
                        result_len = len(result_content) if result_content else 0
                        # Extract entry names for quick inspection
                        try:
                            entries = json.loads(result_content) if result_content else []
                            entry_names = [e.get("name", "?") for e in entries]
                            self.logger.info(
                                f"  list_directory step={self.step_count} path='{dir_path}' "
                                f"entries={len(entries)} names={entry_names}"
                            )
                        except json.JSONDecodeError:
                            self.logger.info(
                                f"  list_directory step={self.step_count} path='{dir_path}' "
                                f"result_len={result_len} (not valid JSON)"
                            )
                    self.messages.append({
                        "role": "user",
                        "content": f"[TOOL_RESULT]\n{json.dumps(step_entry['result'], indent=2)}\n[TOOL_RESULT]",
                    })

                    # If the tool failed, re-send the system prompt prefixed with
                    # "REMINDER: " as a user message so the LLM sees its own
                    # instructions and can self-correct.
                    tool_result = step_entry.get("result", {})
                    if not tool_result.get("success", True):
                        self.logger.info(
                            f"  Tool '{tool_name}' failed — injecting tool format reminder"
                        )
                        # Format reminder — tell the LLM how to call tools
                        # Use prefixed markers so the example matches what the agent expects
                        m_start = _marker(self.instance_prefix, "TOOL_START")
                        m_end = _marker(self.instance_prefix, "TOOL_END")
                        m_name = _marker(self.instance_prefix, "TOOL_NAME")
                        m_param = _marker(self.instance_prefix, "PARAM")
                        self.messages.append({
                            "role": "user",
                            "content": (
                                f"REMINDER: The tool call format is as follows:\n"
                                f"{m_start}\n"
                                f"{m_name}\n"
                                "a relevant tool name\n"
                                f"{m_param}\n"
                                "a relevant param name\n"
                                "a relevant param value\n"
                                f"{m_end}\n"
                                f"Each parameter uses one {m_param} tag: key on the first line, value on the following line(s). "
                                "Please use a tool call to continue."
                            ),
                        })

                    # Log the step
                    self.step_history.append(step_entry)
                    # Persist the step to disk
                    self._persist_step(self.step_count, step_entry)
                    if self._step_callback:
                        try:
                            self._step_callback({
                                "type": "step",
                                "step": self.step_count,
                                "tool": tool_name,
                                "params": params,
                                "result": step_entry["result"],
                            })
                        except Exception:
                            pass

                    # Continue to next step
                    continue

                # No tool calls - check for completion
                if done:
                    final_summary = summary
                    # Add the DONE summary as a user-visible message so it shows up nicely in the UI
                    self.messages.append({
                        "role": "user",
                        "content": f"[COMPLETION]\n{summary}",
                    })
                    self.logger.info(f"Agent completed: {summary}")
                    self._update_status("completed", summary=final_summary)
                    break

                # No tool calls - LLM didn't produce a valid tool call.
                # Send a format reminder so the LLM knows how to invoke tools properly.
                self.logger.warning(
                    f"No tool calls in response (step {self.step_count}). "
                    f"Response preview: {response}"
                )

                if self.llm.was_runaway:
                    self.logger.info(
                        f"Runaway truncation detected (response >= {_RUNAWAY_CHAR_THRESHOLD} chars). "
                        f"Injecting runaway-specific format reminder."
                    )
                    # For runaway truncations: do NOT append the raw response
                    # (it's a truncated mess that only confuses the LLM).
                    # Instead, inject a clean reminder that tells the LLM it
                    # was cut off and needs to start over with a tool call.
                    m_start = _marker(self.instance_prefix, "TOOL_START")
                    m_end = _marker(self.instance_prefix, "TOOL_END")
                    m_name = _marker(self.instance_prefix, "TOOL_NAME")
                    m_param = _marker(self.instance_prefix, "PARAM")
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "Your previous response was cut off — you produced more than "
                            f"{_RUNAWAY_CHAR_THRESHOLD} characters without emitting a tool call. "
                            "The system truncated your response. Please restart with a concise "
                            "tool call using this exact format:\n"
                            f"{m_start}\n"
                            f"{m_name}\n"
                            "a relevant tool name\n"
                            f"{m_param}\n"
                            "a relevant param name\n"
                            "a relevant param value\n"
                            f"{m_end}\n"
                            f"Each parameter uses one {m_param} tag: key on the first line, value on the following line(s). "
                            "Keep your response short and output ONLY the tool call."
                        ),
                    })
                else:
                    # Append the raw response as-is so the LLM can see its own output
                    self.messages.append({
                        "role": "assistant",
                        "content": response,
                    })
                    # Format reminder — tell the LLM how to call tools
                    # Use prefixed markers so the example matches what the agent expects
                    m_start = _marker(self.instance_prefix, "TOOL_START")
                    m_end = _marker(self.instance_prefix, "TOOL_END")
                    m_name = _marker(self.instance_prefix, "TOOL_NAME")
                    m_param = _marker(self.instance_prefix, "PARAM")
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "Your response did not include a tool call. "
                            "To take an action, you MUST output a tool call using this exact format:\n"
                            f"{m_start}\n"
                            f"{m_name}\n"
                            "a relevant tool name\n"
                            f"{m_param}\n"
                            "a relevant param name\n"
                            "a relevant param value\n"
                            f"{m_end}\n"
                            f"Each parameter uses one {m_param} tag: key on the first line, value on the following line(s). "
                            "Please use a tool call to continue."
                        ),
                    })
                self.step_history.append({
                    "step": self.step_count,
                    "tool": "llm_response",
                    "params": {},
                    "result": {"content": response, "success": False, "error": "no_tool_call"},
                    "timestamp": time.time(),
                })
                # Persist the failed step to disk
                self._persist_step(self.step_count, self.step_history[-1])
                if self._step_callback:
                    try:
                        self._step_callback({
                            "type": "step",
                            "step": self.step_count,
                            "tool": "llm_response",
                            "params": {},
                            "result": {"success": False, "content": "No tool call - LLM continued"},
                        })
                    except Exception:
                        pass
                continue

            return {
                "status": "completed" if final_summary else "max_steps_reached",
                "steps": self.step_count,
                "summary": final_summary,
                "max_steps": self.max_steps,
                "step_history": self.step_history,
            }

        except Exception as e:
            self.logger.error(f"Engine fatal error: {e}", exc_info=True)
            self._update_status("error", error=str(e))
            return {"status": "error", "error": str(e), "steps": self.step_count}

    def _close_log(self) -> None:
        """Flush and close all log handlers, then move the temp log to log.txt."""
        try:
            for handler in self.logger.handlers[:]:
                handler.close()
                self.logger.removeHandler(handler)
        except Exception:
            pass
        # Move the temp log file to the real log.txt (atomic on same filesystem)
        if hasattr(self, '_log_tmp_path') and os.path.exists(self._log_tmp_path):
            try:
                os.replace(self._log_tmp_path, self.log_file)
            except Exception:
                try:
                    os.remove(self._log_tmp_path)
                except OSError:
                    pass

    def close(self) -> None:
        """Public cleanup: close log, remove any stale temp files."""
        self._close_log()


def run(project_config: Dict[str, Any], output_dir: Optional[str] = None,
        step_callback=None) -> Dict[str, Any]:
    """Run the agentic engine with the given project configuration."""
    if output_dir is None:
        # aib_instance lives next to the exe (not relative to rootDirectory)
        from agent_engine._paths import get_exe_dir
        pid = project_config.get("id", project_config.get("job_id", ""))
        output_dir = os.path.join(get_exe_dir(), "aib_instance", pid, "output")
    engine = AgentEngine(project_config, output_dir=output_dir,
                         step_callback=step_callback)
    try:
        return engine.run()
    finally:
        engine.close()


if __name__ == "__main__":
    config_json = os.getenv("AIB_PROJECT_CONFIG")
    if config_json:
        config = json.loads(config_json)
    else:
        # Load instructions from file (to avoid env var length limits)
        instructions_file = os.environ.get("AIB_INSTRUCTIONS_FILE", "")
        if instructions_file and os.path.exists(instructions_file):
            with open(instructions_file, 'r', encoding='utf-8') as f:
                instructions = f.read()
        else:
            instructions = os.environ.get("AIB_INSTRUCTIONS", "")
        config = {
            "rootDirectory": EngineConfig.get_root_directory(),
            "instructions": instructions,
            "job_id": str(int(time.time() * 1000)),
        }

    result = run(config)
    print(json.dumps(result, indent=2))
