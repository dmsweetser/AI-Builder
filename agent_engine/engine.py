"""Agent Engine - the main orchestrator."""

import os
import re
import json
import hashlib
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
from agent_engine import context_manager as ctx_mgr
from agent_engine import auto_followup


import random as _random
import time as _time
import urllib.error as _urllib_error


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token for English/code."""
    return max(1, len(text) // 4)


def _has_complete_json_object(text: str) -> bool:
    """Check if text contains a complete top-level JSON object.

    Tracks brace depth and string state to avoid false positives from
    '}' characters inside strings or nested objects. Returns True only
    when a complete JSON object (depth returns to 0) is present AND
    the extracted substring is valid JSON.
    """
    depth = 0
    in_string = False
    escape_next = False
    start = None
    for i, ch in enumerate(text):
        if escape_next:
            escape_next = False
            continue
        if in_string:
            if ch == '\\':
                escape_next = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == '{':
                if depth == 0:
                    start = i
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0 and start is not None:
                    candidate = text[start:i + 1]
                    try:
                        json.loads(candidate)
                        return True
                    except json.JSONDecodeError:
                        pass
            elif ch == '[':
                if depth == 0:
                    start = i
                depth += 1  # Track arrays at top level too
            elif ch == ']':
                depth -= 1
                if depth == 0 and start is not None:
                    candidate = text[start:i + 1]
                    try:
                        json.loads(candidate)
                        return True
                    except json.JSONDecodeError:
                        pass
    return False


def _complete_json_object_end(text: str) -> Optional[int]:
    """Return the index just past the FIRST complete top-level JSON object
    in ``text`` (valid JSON, brace/bracket-depth aware, string-aware), or
    None if no complete object is present.

    Used by the streaming early-cutoff: the stream may only be cut once a
    complete object exists and no ``{`` follows it. If a ``{`` appears
    after the first complete object, the model may be starting a second
    tool call in the same response, so the stream must keep reading —
    cutting there silently discards that call.
    """
    depth = 0
    in_string = False
    escape_next = False
    start = None
    for i, ch in enumerate(text):
        if escape_next:
            escape_next = False
            continue
        if in_string:
            if ch == '\\':
                escape_next = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch in '{[':
                if depth == 0:
                    start = i
                depth += 1
            elif ch in '}]':
                depth -= 1
                if depth == 0 and start is not None:
                    try:
                        json.loads(text[start:i + 1])
                        return i + 1
                    except json.JSONDecodeError:
                        pass
                    start = None
    return None


def _should_cutoff_stream(text: str) -> bool:
    """True when the streaming response may safely be cut off.

    Safe only when a complete JSON object exists and nothing after it can
    be the start of another tool call (no ``{`` in the tail). A tail of
    pure prose/fences is tolerated up to a bound, so a model that rambles
    after its first object is still cut rather than streamed forever.
    """
    end = _complete_json_object_end(text)
    if end is None:
        return False
    tail = text[end:]
    if '{' in tail:
        # A second tool call has started — keep reading so it is not lost.
        return False
    if not tail.strip().strip('`').strip():
        # Buffer ends with the complete object (plus whitespace/fences):
        # the model is done — cut immediately, as before.
        return True
    # Prose after the first object: give the model a short grace window
    # (the usual lead-in to a second fenced call) before cutting; once the
    # prose tail exceeds the bound without a '{', it is rambling, not
    # starting another call, so cut.
    return len(tail) > _POST_OBJECT_TAIL_LIMIT


# Max chars of prose/fences allowed after the first complete JSON object
# before the stream is cut. Large enough to cover "---\nNow completing
# the task:\n\n```json\n" (the usual lead-in to a second call), small
# enough to stop a model narrating indefinitely after its tool call.
_POST_OBJECT_TAIL_LIMIT = 400


# ---------------------------------------------------------------------------
# Runaway guards (streaming, in LLMClient._call_custom_endpoint).
#
# Two distinct failure modes, two distinct limits:
#
# 1. PRE-START runaway: the model rambles (essay, repeated reasoning,
#    hallucinated prose) and never starts a real tool call. Cut once the
#    buffer exceeds _RUNAWAY_CHAR_THRESHOLD without a *validated* tool-call
#    start (see _has_valid_tool_call_start). The old check required a
#    *complete* JSON object, which killed legitimate long calls (a
#    write_file payload is still mid-string at 500 chars) and let a
#    35K-char essay through if it eventually contained any '{'. A
#    validated start — a top-level "tool" key naming a registered tool,
#    followed by at least one well-formed parameter key — is strong
#    evidence real work has begun, so the pre-start limit disarms.
#
# 2. IN-FLIGHT runaway: a call has started but never concludes (the model
#    streams an unbounded string, e.g. a write_file that never closes).
#    Cut once the buffer exceeds _IN_FLIGHT_CHAR_THRESHOLD with no
#    complete object yet. This is a safety net only — it is set far above
#    any legitimate single call (max_tokens is 8192, ~32K chars) so it
#    never fires on a call that is merely long.
#
# Both cuts set was_runaway so the engine sends the runaway-specific
# reminder instead of feeding the truncated mess back as history.
# ---------------------------------------------------------------------------
_RUNAWAY_CHAR_THRESHOLD = 500
_IN_FLIGHT_CHAR_THRESHOLD = 40000


def _has_valid_tool_call_start(text: str, valid_tool_names=None) -> bool:
    """True if *text* contains the start of a plausible, valid tool call.

    A start counts only when ALL of these hold, scanning the first
    top-level JSON object (string-aware, so a '{' or '}' inside a string
    value cannot fake it):

    * the object opens with a top-level ``"tool"`` key whose string value
      is a registered tool name (when *valid_tool_names* is given; an
      unknown name is a hallucinated call, not a start), and
    * at least one further top-level key follows it, in the form
      ``"key": <value>`` — a parameter, ``rationale``, or anything else.
      A bare ``{"tool": "write_file"`` with no param yet is not enough:
      it may be an abandoned stub, and the pre-start limit should still
      apply until the model commits to a parameter.

    This is deliberately a *prefix* check: the object need not be
    complete. That is the whole point — a write_file with 20K chars of
    content still streaming is a started call and must not be cut by the
    pre-start limit. Conversely, prose mentioning a tool name, a '{'
    inside a code sample, or ``{"tool": "not_a_tool"}`` do not count.
    """
    if not text or '"' not in text:
        return False
    # Find the first '{' that is not inside a string.
    i = 0
    in_string = False
    escape = False
    start = None
    while i < len(text):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == '{':
            start = i
            break
        i += 1
    if start is None:
        return False

    def _skip_ws(pos: int) -> int:
        while pos < len(text) and text[pos] in ' \t\r\n':
            pos += 1
        return pos

    def _read_string(pos: int):
        """Read a JSON string starting at text[pos] == '"'.
        Returns (value, next_pos) or (None, pos) if unterminated/invalid."""
        if pos >= len(text) or text[pos] != '"':
            return None, pos
        pos += 1
        out = []
        while pos < len(text):
            ch = text[pos]
            if ch == '\\' and pos + 1 < len(text):
                nxt = text[pos + 1]
                if nxt in '"\\/':
                    out.append(nxt)
                elif nxt == 'n':
                    out.append('\n')
                elif nxt == 't':
                    out.append('\t')
                elif nxt == 'r':
                    out.append('\r')
                elif nxt == 'b':
                    out.append('\b')
                elif nxt == 'f':
                    out.append('\f')
                elif nxt == 'u' and pos + 5 < len(text) + 1 and pos + 5 < len(text):
                    try:
                        out.append(chr(int(text[pos + 2:pos + 6], 16)))
                        pos += 4
                    except ValueError:
                        return None, pos
                else:
                    # Unknown escape — treat literally; still a string.
                    out.append(nxt)
                pos += 2
                continue
            if ch == '"':
                return ''.join(out), pos + 1
            out.append(ch)
            pos += 1
        return None, pos  # unterminated

    pos = _skip_ws(start + 1)
    key, pos = _read_string(pos)
    if key != 'tool':
        return False
    pos = _skip_ws(pos)
    if pos >= len(text) or text[pos] != ':':
        return False
    pos = _skip_ws(pos + 1)
    tool_name, pos = _read_string(pos)
    if not tool_name:
        return False
    if valid_tool_names is not None and tool_name not in valid_tool_names:
        return False
    # Require at least one further top-level key: "key": <value-start>.
    # The value need not be complete (it may still be streaming), but the
    # key and colon must be present and the key must be a non-empty string.
    pos = _skip_ws(pos)
    if pos >= len(text) or text[pos] != ',':
        return False
    pos = _skip_ws(pos + 1)
    next_key, pos = _read_string(pos)
    if not next_key:
        return False
    pos = _skip_ws(pos)
    return pos < len(text) and text[pos] == ':'


# ---------------------------------------------------------------------------
# Repetition guard: detect when a SINGLE LLM response contains repeated
# sentences or phrases (e.g. the same sentence repeated many times).
# When detected, truncate the response and warn the LLM so it can self-correct.
# ---------------------------------------------------------------------------
_SENTENCE_REPETITION_THRESHOLD = 3  # same sentence seen this many times → trigger
_SENTENCE_MIN_LENGTH = 30           # ignore sentences shorter than this (noise)


def _is_repetitive(response: str) -> bool:
    """Return True if *response* contains repeated sentences within itself.

    Splits the response into sentences (on '. ', '! ', '? ', or
    end-of-string), counts occurrences of each normalised sentence,
    and flags repetition when any sentence appears >= threshold times
    and is long enough to be meaningful.
    """
    if not response or len(response.strip()) < _SENTENCE_MIN_LENGTH:
        return False

    # Split on sentence-ending punctuation followed by whitespace or EOS
    sentences = re.split(r'(?<=[.!?])\s+', response.strip())
    if len(sentences) < _SENTENCE_REPETITION_THRESHOLD:
        return False  # not enough sentences to be repetitious

    # Normalise: lowercase + strip whitespace for comparison
    seen: Dict[str, int] = {}
    for s in sentences:
        norm = s.strip().lower()
        if len(norm) < _SENTENCE_MIN_LENGTH:
            continue
        seen[norm] = seen.get(norm, 0) + 1
        if seen[norm] >= _SENTENCE_REPETITION_THRESHOLD:
            return True
    return False


class LLMClient:
    """Interface for calling the LLM (OpenAI-compatible endpoint)."""

    MAX_RETRIES = 3
    BASE_DELAY = 2.0  # seconds
    MAX_CALL_TIME = 7200  # seconds - hard timeout per LLM call
    MIN_CALL_INTERVAL = 1.0  # seconds — minimum delay between LLM calls to avoid 429 rate limits

    def __init__(self, audit_dir: Optional[str] = None, stop_event=None,
                 terminated_event=None):
        self._prompt_file_counter = 0
        self._audit_dir = audit_dir
        self.was_runaway = False
        self._stop_event = stop_event  # Optional: signal to abort mid-stream
        self._terminated_event = terminated_event  # Optional: stronger abort signal
        self._last_call_time: Optional[float] = None  # timestamp of last LLM call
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
        # --- LLM call pacing: enforce minimum interval to avoid 429 rate limits ---
        now = time.time()
        if self._last_call_time is not None:
            elapsed = now - self._last_call_time
            if elapsed < self.MIN_CALL_INTERVAL:
                delay = self.MIN_CALL_INTERVAL - elapsed
                logging.debug(f"LLM pacing: waiting {delay:.1f}s (last call {elapsed:.1f}s ago)")
                _time.sleep(delay)
        self._last_call_time = time.time()

        import ssl

        endpoint_url = EngineConfig.get_custom_endpoint_url()
        api_key = EngineConfig.get_custom_api_key()
        model_name = EngineConfig.get_custom_model_name()
        timeout = EngineConfig.get_timeout()

        if not all([endpoint_url, model_name]):
            raise EngineError("Missing custom endpoint credentials: CUSTOM_ENDPOINT_URL and CUSTOM_MODEL_NAME required")

        # Safety net: the engine loop trims before each call, but this
        # is the last chance to guarantee the prompt fits the window
        # (e.g. a single huge tool result appended after the last trim).
        # Same deterministic, prefix-preserving trimmer — no-op when
        # the prompt already fits.
        _window = EngineConfig.get_max_context_tokens()
        if _window > 0:
            _budget = ctx_mgr.prompt_budget(
                _window,
                output_reserve=EngineConfig.get_context_output_reserve(),
            )
            if _budget > 0 and ctx_mgr.total_context_tokens(messages) > _budget:
                messages = ctx_mgr.trim_messages_to_context(
                    messages, _budget, keep_last=6
                )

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
            "max_tokens": 8192,  # Limit response length to prevent truncation
        }
        # Stop the model from generating after a complete JSON tool call block.
        # The LLM is told in the system prompt it will be cut off after
        # the closing brace, so it should produce exactly one tool call and stop.
        # Use "]\n\n" as stop sequence - this matches the end of a JSON array
        # followed by blank lines, which won't appear in tool call responses
        # but will terminate runaway responses.
        # NOTE: We do NOT use "}" as stop because it matches the first } inside
        # nested JSON objects (e.g., closing "params": {}), truncating the response.
        # Instead, rely on the early-cutoff detection in the streaming loop which
        # checks for a complete JSON object by tracking brace depth.
        payload["stop"] = ["}\n\n\n\n"]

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

        # Per-call flag: reset here so a runaway from a previous step does
        # not make every later no_tool_call look like a truncation.
        self.was_runaway = False

        # Registered tool names for validating a tool-call *start* in the
        # streaming runaway guard. Best-effort: if the registry cannot be
        # built here, fall back to name-only validation (any non-empty
        # "tool" value counts) rather than disabling the guard.
        try:
            _valid_tool_names = frozenset(get_registry().tool_names())
        except Exception:
            _valid_tool_names = None

        content = ""
        reasoning = ""
        _last_persisted_len = 0  # chars of `content` last written to response_file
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
                                # Persist a live copy of the partial response
                                # so a crash mid-stream still leaves the
                                # in-flight text on disk. The old check
                                # `len(content) % 100 == 0` almost never
                                # fired (chunk sizes rarely land on a
                                # multiple of 100), so this was dead code.
                                if response_file and len(content) - _last_persisted_len >= 1000:
                                    _last_persisted_len = len(content)
                                    with open(response_file, 'w', encoding='utf-8') as rf:
                                        rf.write(content)
                                # Early cutoff: stop reading the stream once a
                                # complete JSON tool call is present AND no
                                # further '{' has started after it — the model
                                # has finished its response. Cutting on the
                                # FIRST complete object alone silently discards
                                # a second tool call emitted in the same
                                # response (e.g. kb_update_map followed by
                                # task_completed), which then deadlocks the
                                # KB gate. Use brace-depth tracking to avoid
                                # truncating on nested closing braces (e.g.,
                                # inside edit_file revision content).
                                if _should_cutoff_stream(content):
                                    break
                                # Runaway guards (see _RUNAWAY_CHAR_THRESHOLD /
                                # _IN_FLIGHT_CHAR_THRESHOLD above). The
                                # pre-start guard fires only when no
                                # *validated* tool-call start has been seen —
                                # a write_file still streaming its content
                                # string is a started call and must not be
                                # cut. Once a start is validated, only the
                                # far-higher in-flight cap applies, and only
                                # until a complete object exists.
                                if _complete_json_object_end(content) is None:
                                    if len(content) > _RUNAWAY_CHAR_THRESHOLD and not _has_valid_tool_call_start(content, _valid_tool_names):
                                        logging.warning(
                                            f"Runaway response truncated at {_RUNAWAY_CHAR_THRESHOLD} chars "
                                            f"with no valid tool call started yet (step {step}). "
                                            f"Response length: {len(content)} chars."
                                        )
                                        self.was_runaway = True
                                        content = content[:_RUNAWAY_CHAR_THRESHOLD]
                                        break
                                    if _IN_FLIGHT_CHAR_THRESHOLD > 0 and len(content) > _IN_FLIGHT_CHAR_THRESHOLD:
                                        logging.warning(
                                            f"Runaway response truncated at {_IN_FLIGHT_CHAR_THRESHOLD} chars "
                                            f"with no complete tool call yet (step {step}). "
                                            f"Response length: {len(content)} chars."
                                        )
                                        self.was_runaway = True
                                        content = content[:_IN_FLIGHT_CHAR_THRESHOLD]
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
# JSON tool call parser
# ====================================================================

def _find_json_objects(text: str) -> List[str]:
    """Find all top-level JSON objects in text.

    Strips markdown code blocks, then uses brace-depth tracking with
    string awareness to locate complete JSON objects.
    """
    # Strip markdown code blocks
    text = re.sub(r'```(?:json)?\s*([\s\S]*?)```', r'\1', text)

    objects: List[str] = []
    i = 0
    n = len(text)

    while i < n:
        if text[i] == '{':
            depth = 0
            in_string = False
            escape = False
            start = i

            while i < n:
                ch = text[i]

                if in_string:
                    if escape:
                        escape = False
                        i += 1
                        continue
                    if ch == '\\':
                        escape = True
                        i += 1
                        continue
                    if ch == '"':
                        in_string = False
                else:
                    if ch == '"':
                        in_string = True
                    elif ch == '{':
                        depth += 1
                    elif ch == '}':
                        depth -= 1
                        if depth == 0:
                            objects.append(text[start:i + 1])
                            i += 1
                            break
                i += 1
            else:
                i += 1
        else:
            i += 1

    return objects


def _try_parse_json(text: str) -> Optional[dict]:
    """Try to parse text as JSON with tolerant fallbacks.

    Strategies (in order):
      1. Standard json.loads
      2. Fix trailing commas (", }" -> " }")
      3. Fix single quotes to double quotes
      4. Replace actual newlines inside strings with \\n escape
    """
    # 1. Standard parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # 2. Fix trailing commas
    fixed = re.sub(r',\s*}', '}', text)
    try:
        return json.loads(fixed)
    except json.JSONDecodeError:
        pass

    # 3. Fix single quotes (only when no double-quoted strings with
    #    embedded single quotes exist)
    if "'" in text and '"' not in text:
        fixed = text.replace("'", '"')
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            pass

    # 4. Replace actual newlines/tabs inside strings with \\n / \\t escapes
    result: List[str] = []
    i = 0
    in_string = False
    escape = False
    while i < len(text):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
                result.append(ch)
            elif ch == '\\':
                escape = True
                result.append(ch)
            elif ch == '"':
                in_string = False
                result.append(ch)
            elif ch == '\n':
                result.append('\\n')
            elif ch == '\r':
                result.append('\\r')
            elif ch == '\t':
                result.append('\\t')
            else:
                result.append(ch)
        else:
            if ch == '"':
                in_string = True
                result.append(ch)
            else:
                result.append(ch)
        i += 1

    try:
        return json.loads(''.join(result))
    except json.JSONDecodeError:
        pass

    return None


def parse_tool_calls(response: str) -> List[Tuple[str, Dict[str, str], Optional[str]]]:
    """Parse tool calls from LLM response using flat JSON format.

    Format: {"tool": "x", "path": "a", "rationale": "b"}
    All parameters are top-level keys — no "params" wrapper.

    REJECTS legacy nested format: {"tool": "x", "params": {"path": "a"}}

    Returns a list of (tool_name, params_dict, rationale_or_None) tuples.
    """
    json_strs = _find_json_objects(response)

    calls: List[Tuple[str, Dict[str, str], Optional[str]]] = []
    for js in json_strs:
        obj = _try_parse_json(js)
        if obj is None:
            continue

        tool_name = obj.get("tool", "")
        if not tool_name:
            continue

        rationale = obj.get("rationale")

        # Reject legacy nested format: if the ONLY non-reserved key is "params",
        # the LLM used the old format — skip it.
        reserved = {"tool", "params", "rationale"}
        non_reserved = {k: v for k, v in obj.items() if k not in reserved}

        if "params" in obj and len(non_reserved) == 0:
            # Legacy nested format detected — reject it.
            continue

        # Flat format: all non-reserved keys are parameters
        params = non_reserved

        calls.append((tool_name, params, rationale))

    return calls


def is_done(response: str) -> Tuple[bool, str]:
    """Check if the LLM has indicated completion via task_completed tool call.

    Flat format: {"tool": "task_completed", "summary": "..."}

    Args:
        response: The LLM response text (raw, with JSON tool blocks).

    Returns:
        (True, summary) if task_completed was found, (False, "") otherwise.
    """
    json_strs = _find_json_objects(response)

    for js in json_strs:
        obj = _try_parse_json(js)
        if obj is None:
            continue

        if obj.get("tool") != "task_completed":
            continue

        summary = obj.get("summary", "Task completed.")
        return True, summary

    return False, ""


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
    "list_directory": "Use list_directory with a higher 'depth' parameter to explore subdirectories recursively.",
    "search_files": "Use search_files with a 'directory' parameter to narrow the search scope.",
    "grep_code": "Use grep_code with a 'directory' parameter to narrow the search scope.",
}


def truncate_tool_result(content: str, max_length: int, tool_name: str) -> Tuple[str, bool]:
    """Truncate a tool result if it exceeds max_length characters.

    Returns (truncated_content, was_truncated).
    When truncated, appends a notice telling the LLM it can use filters.
    """
    if max_length <= 0 or len(content) <= max_length:
        return content, False

    # Count lines for richer truncation feedback
    total_lines = content.count('\n') + (1 if content and not content.endswith('\n') else 0)
    truncated_lines = content[:max_length].count('\n') + (1 if max_length > 0 and not content[:max_length].endswith('\n') else 0)
    # Keep first N chars + last 200 for context
    truncated = content[:max_length] + "\n\n... [TRUNCATED - output was too long, "
    truncated += f"showing first {max_length} of {len(content)} characters ({truncated_lines} of {total_lines} lines)]"

    # Add guidance on how to filter
    filter_hint = TOOLS_WITH_FILTERS.get(tool_name)
    if filter_hint:
        truncated += f"\n\n[HINT] Result was truncated. Try narrowing your query: {filter_hint}"

    return truncated, True


def build_system_prompt(tools: List[Dict[str, Any]]) -> str:
    """Build the system prompt that defines the agentic workflow.

    Args:
        tools: List of tool definitions from the registry.
    """
    tool_defs = ""
    for t in tools:
        tool_defs += f"\n  - {t['name']}: {t['description']}"
        if t.get('parameters'):
            tool_defs += "\n    Required parameters:"
            for pk, pv in t['parameters'].items():
                tool_defs += f"\n      - {pk}: {pv}"

    example_block = json.dumps({
        "tool": "write_file",
        "path": "src/hello.py",
        "content": '"""Hello module."""\nfrom src.main import greet\n\nif __name__ == "__main__":\n    print(greet("World"))',
        "rationale": "Writing the entry point file with the greet function import."
    }, indent=2)

    return f'''You are an expert code engineer working inside a bounded tool environment.
You NEVER execute code directly. You ONLY use the tools below to explore, read, modify, and verify code.

AVAILABLE TOOLS:{tool_defs}

WORKFLOW:
1. EXPLORE: Use list_directory, search_files, and grep_code to understand the project structure.
2. UNDERSTAND: Use read_file to inspect relevant code. Use kb_query to search for any relevant existing knowledge.
3. PLAN: Decide what changes are needed. For large codebases, focus on specific files.
4. MODIFY: Use write_file (new files), edit_file (targeted changes), or delete_file.
5. VERIFY: After every edit_file or write_file the engine automatically runs check_syntax and re-reads the file for you — you will see the check_syntax result as a normal tool step. Fix any syntax errors it reports before continuing.
6. ITERATE: Fix any errors until done.
7. COMPLETE: When all work is done, use the task_completed tool to signal completion.

COMPLETION:
- The ONLY way to conclude a run is to use the task_completed tool.
- When you have finished all the work described in the task instructions, call task_completed with a summary of all changes made.
- Before calling task_completed, consolidate any knowledge gains using kb_write or kb_update, if they are available.
- Do NOT use task_completed until you have actually used tools and made changes.
- If you are unsure whether the task is complete, review the task instructions and verify all requirements are met.

-RULES:
- edit_file PREFERRED form (content-anchored, immune to line-number drift): path, old_text (exact text copied from a recent read), new_text (the replacement). old_text must appear exactly once in the file — include enough surrounding lines to make it unique. Do NOT guess line numbers when you can anchor on content.
- edit_file line-range form (fallback only): path, line_start (int), line_end (int), content (string). Use it only when you cannot anchor on unique content (e.g. appending at end of file: line_start = line_end = total_lines + 1). Line numbers go stale after any edit that adds/removes lines — re-read before using them.
- edit_file validates before writing: a replacement that would break Python syntax is REFUSED and the file is left unchanged, with the error and current lines shown. If an edit is refused, fix the replacement from the shown context — do not retry the same content. Unindented replacements inside indented blocks are re-indented automatically; if you see "INDENTATION AUTO-REPAIRED", verify the result.
- read_file is your default file reader — it includes size info (chars, lines, bytes) in its summary. If the file is large, its content may be truncated but the summary tells you the full size.
- When a file is critical to understanding the task, prefer read_full_file to get the complete content in one call rather than risking truncated output with read_file.
- Use read_full_file when you need the complete file to make informed editing decisions — for example, when you need to see the full structure of a config file, a small module, or a file where context from the end is needed to edit the beginning correctly.
- ALWAYS include ALL required parameters for every tool call. Missing parameters will cause errors.
- If the user asks you to run a tool, you must ALWAYS IMMEDIATELY execute the closest matching existing tool before you create a new one
- Keep edits focused and small - one change at a time.
- For Java projects with JAR dependencies, use decompile_jar to inspect them.
- For large codebases, be selective: grep for relevant code, don't read everything.
- You have a maximum of {EngineConfig.get_max_steps()} steps total. Use them wisely.
- To create a new tool, use create_tool. It proposes the tool for user approval - it does NOT execute arbitrary code. Wait for user approval in the live feed before expecting the tool to be available. The tool code must define a class that inherits from BaseTool with name, description, parameters, and an execute(params) method.
- If the user asks you to do something you CANNOT do with the currently available tools (e.g., run a shell command, execute a script, make an HTTP request, compile code, run tests, use a specific CLI tool), you SHOULD create a tool to do it. Use create_tool to propose a Python tool that implements the requested functionality, then wait for approval. Do NOT give up, do NOT say you cannot do it, and do NOT just write a script and stop — create a proper tool so the functionality is reusable.
- Use respond_to_user to communicate findings, status updates, or questions to the user.
- Use request_user_input when you need clarification or a decision before proceeding.

CODE FORMATTING (CRITICAL - READ CAREFULLY):
- When writing code in tool parameters (write_file content, edit_file revision content, etc.), write the code EXACTLY as it should appear in the file.
- Do NOT escape quotes, backslashes, or any other characters. Write raw, unescaped code.
- Do NOT wrap code in JSON, do NOT use backslash-escaping (e.g., do NOT write \\\\\" or \\\\\\\\"), do NOT use any serialization format.
- The parameter value IS the raw file content — not a JSON string, not an escaped string.
- Example: if the file should contain print("hello"), write print("hello") — NOT print(\"hello\") — NOT print(\"hello\").
- This applies to ALL tool parameters that contain code or file content.
- IMPORTANT: In JSON string values, use \\\\n for newlines. Do NOT put actual newline characters inside JSON strings.

FILE READING (CRITICAL - READ CAREFULLY):
- `read_file` is the DEFAULT — use it first for every file. It may truncate content at 10000 chars,
  but its summary always tells you the total size (chars, lines, bytes).
- `read_full_file` bypasses ALL truncation and returns the ENTIRE file.
  When a file is critical to your task,
  use read_full_file to get the complete content in one call. This is more
  efficient than read_file (which may truncate) and prevents you from missing
  important details. Use read_full_file for small config files, small modules,
  or any file where you need full context to make correct editing decisions.
  Use read_file with a line_range parameter for files that are genuinely too large to read entirely.

JSON TOOL FORMAT (CRITICAL - READ CAREFULLY):
- Your ENTIRE response MUST be exactly ONE JSON object:
  {{
    "tool": "<tool_name>",
    "<param_key>": "<param_value>",
    "rationale": "<optional explanation of your reasoning>"
  }}
- The `tool` field is the tool name (e.g., "write_file", "edit_file", "list_directory").
- All other keys in the JSON object are parameter names and values — no nesting.
- The `rationale` field is optional — use it to explain your reasoning.
- You are FORBIDDEN from writing any other text outside of the JSON object.
- Do NOT write any reasoning, thinking, or explanation text outside the JSON.
- Do NOT write "I will..." or "Let me..." or any natural language.
- Do NOT explain what you are about to do — just DO it with a tool call.

The EXACT format for a tool call is:

{example_block}

Rules for the format:
- Output exactly ONE JSON object per response
- Use "tool" for the tool name, remaining keys are parameters (flat, no nesting), "rationale" is optional
- JSON string values MUST use \\\\n for newlines — do NOT use actual newline characters inside strings

Example:
{example_block}

RESPONSE FORMAT:
After each tool result, your ENTIRE response must be exactly one JSON object:
1. A tool call (see JSON TOOL FORMAT above)
2. A task_completed tool call with a summary of all changes made

You are NOT allowed to write any text outside the JSON object.
Any text outside this format will be ignored.

EARLY CUTOFF: Your response will be AUTOMATICALLY STOPPED as soon as a complete JSON object (the closing brace `` ` }}` ``) is detected. Do NOT write any text after your JSON object — it will be discarded.

IMPORTANT: You are bounded to the project root directory by default. All file paths are relative to it.
You CANNOT read or write files outside the project root unless the task instructions explicitly specify an absolute path (e.g., /tmp/something.py).
When the instructions specify an absolute path, use it directly.

TOOL APPROVAL:
When you use the create_tool to propose a new tool, you MUST wait for user approval before using it.
After calling create_tool, do NOT call the new tool in the same response. Wait for the user to approve it in the UI.
If the tool is approved, it will appear in the tool selector. You can then use it in subsequent steps.
If the tool is rejected, do not use it. Choose a different approach or use existing tools.
You will see a "PENDING TOOL APPROVAL" message in the live feed while waiting for user review.

TOOL FAILURE HANDLING:
- Every tool result includes a "success" field: true means the tool worked, false means it failed.
- When success is false, the "error" field contains the specific reason for failure.
- If a tool fails, you MUST retry with a corrected approach. Do NOT ignore the error and continue.
- NEVER proceed as if a failed tool succeeded. Always address the error before moving on.

CONTEXT MANAGEMENT:
'''


def build_user_prompt(instructions: str, context: str = "") -> str:
    """Build the initial user prompt with the task instructions."""
    prompt = f"""TASK INSTRUCTIONS:
{instructions}

CRITICAL INSTRUCTIONS:
1. You MUST use a tool call to take action. Do NOT just talk about what you will do.
2. Your FIRST action MUST be: `kb_query` to check for any existing knowledge or mental maps. If no relevant domain is found, fallback to `list_directory` with `path='.'`.
3. Do NOT use task_completed until you have actually used tools and gathered information.
4. Your ENTIRE response must be ONLY a JSON object. No other text.
5. Format your tool call EXACTLY like this example:

{{
  "tool": "list_directory",
  "path": "."
}}

STEP 1: Use `kb_query` to check for domain knowledge, then `list_directory` to explore the project structure if needed. Do NOT use task_completed yet - you must take action first."""
    if context:
        prompt += f"\n\nRELEVANT CONTEXT:\n{context}"
    return prompt


def _strip_non_json_code_blocks(response: str) -> str:
    """Strip fenced code blocks that do NOT contain a valid JSON object.

    Code blocks containing a JSON object (e.g. ```json { "tool": "x" }```)
    are preserved so the parser can extract tool calls.  Code blocks that
    contain only non-JSON content (e.g. ```python print("hello")```) are
    stripped to prevent the parser from extracting false-positive tool calls
    from code examples embedded in the LLM's response.

    NOTE: We intentionally do NOT strip inline code blocks (`` `...` ``)
    because doing so would remove backtick-delimited text from the LLM's
    rationale (e.g. "Compiling `class.cs`" would become "Compiling ").
    Fenced blocks are sufficient to prevent false-positive tool call
    extraction from code examples, while inline code preserves the
    rationale's content intact.
    """
    # Match ALL fenced code blocks (any language tag or bare ````)
    result_parts: List[str] = []
    last_end = 0
    for m in re.finditer(r'```[\s\S]*?```', response):
        # Always add text between last match and this one
        if m.start() > last_end:
            result_parts.append(response[last_end:m.start()])
        block = m.group(0)
        # Strip opening ``` and closing ``` to get inner content
        inner = block[3:-3]
        inner_stripped = inner.lstrip()
        # Remove optional language tag (e.g. "json\n", "python\n")
        if '\n' in inner_stripped:
            first_line, _, rest = inner_stripped.partition('\n')
            tag = first_line.strip().lower()
            if tag in ('json', 'python', 'javascript', 'typescript', 'bash',
                       'sh', 'shell', 'plaintext', 'text', 'code', ''):
                inner = rest
        # Try to find a JSON object inside the block
        if _has_complete_json_object(inner):
            # Keep the inner content (stripped of fence delimiters and tag)
            result_parts.append(inner)
        # else: drop this block entirely (stripped)
        last_end = m.end()
    result_parts.append(response[last_end:])
    return ''.join(result_parts)





# ====================================================================
# AgentEngine class (updated for JSON format)
# ====================================================================

class AgentEngine:
    """
    Multi-step agentic code revision engine.

    The engine runs a loop:
    1. Send conversation + tool results to LLM
    2. Parse tool calls from LLM response (JSON format)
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
        # This prefix is prepended to tool names to ensure uniqueness across
        # concurrent agent runs.
        self.instance_prefix = project_config.get("id", "")
        # Generate a default epoch-based prefix if none was provided
        if not self.instance_prefix:
            self.instance_prefix = f"{int(time.time()):08d}"

        # Use caller-provided output_dir (from UI) to ensure consistent
        # aib_instance/<pid>/output/ path for the engine's output directory.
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
        )
        self.messages.append({"role": "system", "content": self.system_prompt})

        # Results tracking
        self.step_count = 0
        self.max_steps = EngineConfig.get_max_steps()
        self.step_history: List[Dict[str, Any]] = []

        # --- Failure-loop tracking (nudges, never terminates) ---
        # Consecutive no_tool_call responses: the format reminder escalates
        # in specificity as this grows; reset on any successful tool call.
        self._consecutive_no_tool_call = 0
        # (tool, params-signature) -> consecutive failure count. When the
        # same call fails twice in a row, the model is told to re-read and
        # change approach instead of re-issuing the identical call.
        self._failure_signatures: Dict[str, int] = {}
        # Completion-gate state: the last successful file edit and whether
        # a check_syntax has run since it. task_completed is blocked while
        # an edit is unverified or a tool failure is unresolved.
        self._last_edit_step = 0
        self._last_syntax_check_step = 0
        self._unresolved_failure = False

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
            if not os.path.exists(projects_file):
                return

            with open(projects_file, 'r', encoding='utf-8') as f:
                projects = _json.load(f)

            for p in projects:
                if p.get("id") == project_id:
                    # Check if any relevant settings changed
                    previous_root = self.project_config.get("rootDirectory", "")
                    previous_instructions = self.project_config.get("instructions", "")

                    new_root = p.get("rootDirectory", "")
                    new_instructions = p.get("instructions", "")

                    if new_root and new_root != previous_root:
                        self.root_dir = new_root
                        self.project_config["rootDirectory"] = new_root
                    if new_instructions and new_instructions != previous_instructions:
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
        """Write a step record to steps.jsonl for logging/observability.

        The authoritative step history is in-memory (self.step_history) and
        in the JobStateRepository.
        """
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
                user_prompt = build_user_prompt(self.instructions)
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

                # Reload project settings to pick up live changes (instructions,
                # enabled_tools, rootDirectory) before each LLM call.
                self._reload_project_settings()
                # Audit conversation history: ensure system message first,
                # then strict user/assistant alternation. Auto-fix any issues.
                self._audit_conversation_history()

                # Context trimming: run on EVERY LLM call, not only past
                # a threshold.  The trimmer is a no-op under budget, and
                # trimming early (while the prefix is still short) is
                # what keeps llama.cpp's KV cache valid: eviction only
                # ever drops middle units, so the leading history stays
                # byte-identical and the cache prefix survives.  The
                # budget is the prompt budget — window minus the reply
                # reserve (max_tokens=8192) and a safety margin — so a
                # "fitting" prompt cannot overflow once generation
                # starts.  Trimming is sticky: self.messages is replaced
                # with the trimmed list, so evicted messages stay
                # evicted instead of re-entering on the next call.
                _window = EngineConfig.get_max_context_tokens()
                if _window > 0:
                    _prompt_budget = ctx_mgr.prompt_budget(
                        _window,
                        output_reserve=EngineConfig.get_context_output_reserve(),
                    )
                    if _prompt_budget > 0:
                        _before = ctx_mgr.total_context_tokens(self.messages)
                        self.messages = ctx_mgr.trim_messages_to_context(
                            self.messages, _prompt_budget, keep_last=6
                        )
                        _after = ctx_mgr.total_context_tokens(self.messages)
                        if _after < _before:
                            self.logger.info(
                                f"Context trimmed: {_before} -> {_after} "
                                f"estimated prompt tokens (budget "
                                f"{_prompt_budget} of {_window} window), "
                                f"{len(self.messages)} messages remaining"
                            )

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
                    # directly from step history.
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
                cleaned = _strip_non_json_code_blocks(response)

                # Parse tool calls using JSON format
                tool_calls = parse_tool_calls(cleaned)
                done, summary = is_done(cleaned)

                # If LLM produced tool calls (with or without task_completed):
                #   - Execute ONLY the first tool call this step (each step
                #     gets a fresh LLM turn with the result fed back).
                #   - Any ADDITIONAL calls parsed from the same response are
                #     NOT discarded: they are re-injected below so they run
                #     on subsequent steps. Silently dropping them deadlocked
                #     runs where the model emitted e.g. kb_update_map +
                #     task_completed together — the KB gate then blocked
                #     task_completed forever because the capture call never
                #     executed.
                if tool_calls:
                    _extra_tool_calls = tool_calls[1:]
                    tool_calls = [tool_calls[0]]  # Only first tool call

                    # --- Format validation: detect non-JSON tool call syntax ---
                    # Some models (especially non-thinking models) produce
                    # malformed syntax like "<|tool_call>...<tool_call|>" instead
                    # of valid JSON. Detect this early so we can give a precise
                    # fix instead of silently failing.
                    _raw_json_objs = _find_json_objects(response)
                    raw_was_malformed = (
                        "<|tool_call>" in response or
                        "<tool_call|>" in response or
                        ("call:" in response and "{" in response and
                         not _raw_json_objs)  # no valid JSON objects found
                    )
                    if raw_was_malformed:
                        self.logger.warning(
                            f"Malformed tool call syntax detected at step {self.step_count}. "
                            f"Model produced non-JSON syntax instead of valid JSON tool calls. "
                            f"Injecting format correction."
                        )
                        self.step_history.append({
                            "step": self.step_count,
                            "tool": "llm_response",
                            "params": {},
                            "result": {
                                "content": response[:_RUNAWAY_CHAR_THRESHOLD],
                                "success": False,
                                "error": "malformed_tool_call_syntax",
                            },
                            "timestamp": time.time(),
                        })
                        self._persist_step(self.step_count, self.step_history[-1])
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "step",
                                    "step": self.step_count,
                                    "tool": "llm_response",
                                    "params": {},
                                    "result": {"success": False, "content": "Malformed syntax — LLM warned"},
                                })
                            except Exception:
                                pass
                        self.messages.append({
                            "role": "user",
                            "content": (
                                "⚠ FORMAT ERROR: Your last response used invalid syntax "
                                "(e.g. <|tool_call>...<tool_call|> or 'call:...' instead of JSON). "
                                "You MUST output exactly ONE valid JSON object. "
                                "Example:\n"
                                "{\n"
                                '  "tool": "list_directory",\n'
                                '  "path": "."\n'
                                "}\n"
                                "No angle brackets, no 'call:' prefix, no markdown. Just pure JSON."
                            ),
                        })
                        continue

                    # --- Repetition guard ---
                    # Check if this single response contains repeated sentences
                    # within itself (e.g. same sentence repeated many times).
                    if _is_repetitive(cleaned):
                        self.logger.warning(
                            f"Repetitive content detected at step {self.step_count}. "
                            f"Truncating and sending repetition warning to LLM."
                        )
                        # Record this as a failed LLM response so the step counter advances
                        self.step_history.append({
                            "step": self.step_count,
                            "tool": "llm_response",
                            "params": {},
                            "result": {
                                "content": response,
                                "success": False,
                                "error": "repetition_detected",
                            },
                            "timestamp": time.time(),
                        })
                        self._persist_step(self.step_count, self.step_history[-1])
                        if self._step_callback:
                            try:
                                self._step_callback({
                                    "type": "step",
                                    "step": self.step_count,
                                    "tool": "llm_response",
                                    "params": {},
                                    "result": {"success": False, "content": "Repetition detected — LLM warned"},
                                })
                            except Exception:
                                pass
                        # Feed a repetition warning back to the LLM so it can self-correct
                        self.messages.append({
                            "role": "user",
                            "content": (
                                "⚠ REPETITION DETECTED: Your last response contained the same sentence repeated multiple times. "
                                "Stop repeating yourself. "
                                "Review what you have already done, pick a DIFFERENT action, and respond with a new tool call."
                            ),
                        })
                        continue

                    # Check if the first tool call is task_completed - this CONCLUDES the run
                    if tool_calls[0][0] == "task_completed":
                        # --- Completion gate: refuse to conclude while work
                        # is unverified. A successful edit with no
                        # check_syntax since it, or an unresolved tool
                        # failure, means the run is not actually done —
                        # the model must verify first. This is a nudge
                        # (the call is rejected and the loop continues),
                        # not a termination.
                        _gate_reason = ""
                        if self._last_edit_step > self._last_syntax_check_step:
                            _gate_reason = (
                                f"the last file edit (step {self._last_edit_step}) "
                                "has not been verified with check_syntax yet"
                            )
                        elif self._unresolved_failure:
                            _gate_reason = (
                                "a tool call failed and has not been resolved "
                                "(no successful check_syntax or tool call since)"
                            )
                        if _gate_reason:
                            self.logger.info(
                                f"task_completed blocked by completion gate: {_gate_reason}"
                            )
                            self.messages.append({
                                "role": "user",
                                "content": (
                                    "⚠ task_completed rejected: "
                                    f"{_gate_reason}. "
                                    "Run check_syntax on the edited file(s) "
                                    "(or fix the failing call) and then call "
                                    "task_completed again."
                                ),
                            })
                            self.step_history.append({
                                "step": self.step_count,
                                "tool": "task_completed",
                                "params": tool_calls[0][1],
                                "result": {
                                    "success": False,
                                    "content": "",
                                    "error": f"Completion gate: {_gate_reason}",
                                },
                                "timestamp": time.time(),
                            })
                            self._persist_step(self.step_count, self.step_history[-1])
                            if self._step_callback:
                                try:
                                    self._step_callback({
                                        "type": "step",
                                        "step": self.step_count,
                                        "tool": "task_completed",
                                        "params": tool_calls[0][1],
                                        "result": self.step_history[-1]["result"],
                                    })
                                except Exception:
                                    pass
                            continue
                        # Extract summary from params
                        task_summary = tool_calls[0][1].get("summary", "Task completed.")
                        rationale = tool_calls[0][2]
                        # Append cleaned response for history
                        if cleaned:
                            self.messages.append({
                                "role": "assistant",
                                "content": cleaned,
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
                        except Exception as e:
                            step_entry = self._build_tool_result_entry(
                                "task_completed", tool_calls[0][1], None, rationale
                            )
                            step_entry["result"]["error"] = str(e)
                            self.logger.error(f"task_completed execution error: {e}")

                        result_dict = step_entry["result"]

                        # Append tool result to messages for history
                        self.messages.append({
                            "role": "user",
                            "content": f"[TOOL_RESULT]\n{json.dumps(step_entry['result'], indent=2)}\n[TOOL_RESULT]",
                        })
                        self.step_history.append(step_entry)
                        # Sync step_history to the job state repo so tools like
                        # task_completed can check prior KB tool calls.
                        self._job_state_repo.append_step(self.job_id, step_entry)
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

                        # CONCLUDE THE RUN only if task_completed succeeded.
                        # If it failed (e.g. KB gate), feed the result back
                        # to the LLM so it can fix the issue.
                        if result_dict.get("success", False):
                            final_summary = task_summary
                            self.messages.append({
                                "role": "user",
                                "content": f"[COMPLETION]\n{final_summary}",
                            })
                            self.logger.info(f"Agent completed via task_completed: {final_summary}")
                            self._update_status("completed", summary=final_summary)
                            break
                        else:
                            # task_completed was rejected — let the LLM handle it.
                            self.logger.info(
                                f"task_completed rejected (success=false): "
                                f"{result_dict.get('error', result_dict.get('content', ''))}"
                            )
                            self.messages.append({
                                "role": "user",
                                "content": (
                                    "Your task_completed call was rejected. "
                                    "Review the result above and take the next appropriate action."
                                ),
                            })
                            # Re-inject any additional calls from the same
                            # response (e.g. a kb_update_map emitted after
                            # task_completed) before continuing.
                            for _extra_name, _extra_params, _extra_rat in _extra_tool_calls:
                                _extra_obj = {"tool": _extra_name, **_extra_params}
                                if _extra_rat:
                                    _extra_obj["rationale"] = _extra_rat
                                self.messages.append({
                                    "role": "user",
                                    "content": (
                                        "You also emitted this additional tool call "
                                        "in the same response. Execute it now — "
                                        "output ONLY this JSON object, nothing else:\n"
                                        f"{json.dumps(_extra_obj, indent=2)}"
                                    ),
                                })
                            # Continue the loop — do NOT break, and do NOT
                            # fall through to the regular-tool path, which
                            # would execute task_completed a second time.
                            continue

                    # Not task_completed - process as regular tool call
                    # Append cleaned response (may be empty or just text)
                    if cleaned:
                        self.messages.append({
                            "role": "assistant",
                            "content": cleaned,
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

                    result = None  # default — overwritten by try block on success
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
                        # Sync to repo for task_completed KB check
                        self._job_state_repo.append_step(self.job_id, step_entry)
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
                        # Sync to repo for task_completed KB check
                        self._job_state_repo.append_step(self.job_id, step_entry)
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

                    # Feed the primary tool result back to the LLM first,
                    # so deterministic follow-ups appear AFTER it in the
                    # conversation — exactly like a normal tool step.
                    self.logger.info(
                        f"  Fed tool result for '{tool_name}' back to LLM "
                        f"(msg length: {len(json.dumps(self.messages))} chars)"
                    )

                    # --- Failure-loop + completion-gate bookkeeping ---
                    _res = step_entry.get("result", {})
                    if _res.get("success", False):
                        # Any successful tool call breaks a no_tool_call streak
                        # and resolves a pending failure flag.
                        self._consecutive_no_tool_call = 0
                        self._failure_signatures.clear()
                        self._unresolved_failure = False
                        if tool_name in ("edit_file", "write_file"):
                            self._last_edit_step = self.step_count
                        elif tool_name == "check_syntax":
                            self._last_syntax_check_step = self.step_count
                    else:
                        self._unresolved_failure = True
                        # Track repeated identical failing calls. The
                        # signature hashes the tool + params so near-
                        # identical retries (same old_text, tweaked
                        # new_text) still count as the same failure.
                        _sig = tool_name + ":" + hashlib.md5(
                            json.dumps(params, sort_keys=True, default=str).encode()
                        ).hexdigest()[:12]
                        _count = self._failure_signatures.get(_sig, 0) + 1
                        self._failure_signatures[_sig] = _count
                        if _count >= 2:
                            self.logger.warning(
                                f"  Stuck-loop: '{tool_name}' has failed "
                                f"{_count} times with the same parameters "
                                f"(step {self.step_count})"
                            )
                            self.messages.append({
                                "role": "user",
                                "content": (
                                    f"⚠ STUCK: This exact {tool_name} call has now failed "
                                    f"{_count} times with the same parameters. "
                                    "Do NOT retry it unchanged. "
                                    + ("Re-read the file with read_full_file and copy "
                                       "old_text exactly from the current content, or "
                                       "use a smaller, content-anchored edit. "
                                       if tool_name == "edit_file" else
                                       "Change your approach — different parameters, "
                                       "a different tool, or a narrower query. ")
                                    + "The file state above is authoritative; your "
                                      "previous attempt was based on stale content."
                                ),
                            })
                    # Log directory listing details for debugging
                    if tool_name == "list_directory":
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

                    # --- Deterministic auto-follow-up ---
                    # Rather than relying on the system prompt, the engine
                    # automatically runs verification after file-modifying
                    # tools.  This replaces:
                    #   • "re-read file after edit_file"
                    #   • "call check_syntax after edit"
                    #   • "verify edit_file result"
                    #   • "re-read file on edit_file failure"
                    #   • "re-read file on write_file failure"
                    #   • "verify delete_file result"
                    #   • "re-read file on delete_file failure"
                    # The automatic check_syntax is injected as a normal
                    # tool step: an assistant request followed by its
                    # [TOOL_RESULT], recorded in step history and streamed
                    # to the UI like any other tool call.
                    try:
                        enabled_tools = set(self.tools.get_enabled_tools())
                    except Exception:
                        enabled_tools = None
                    for followup in auto_followup.run_auto_followups(
                        tool_name, params, result, self.root_dir,
                        step=self.step_count, enabled_tools=enabled_tools,
                    ):
                        # Auto check_syntax results count for the
                        # completion gate: a passing auto-check verifies
                        # the edit just as a manual one would.
                        _fu_res = (followup.step_entry or {}).get("result", {})
                        if followup.step_entry and followup.step_entry.get("tool") == "check_syntax":
                            if _fu_res.get("success", False):
                                self._last_syntax_check_step = self.step_count
                                self._unresolved_failure = False
                            else:
                                self._unresolved_failure = True
                        self.messages.extend(followup.messages)
                        if followup.step_entry is not None:
                            self.step_history.append(followup.step_entry)
                            self._job_state_repo.append_step(self.job_id, followup.step_entry)
                            self._persist_step(self.step_count, followup.step_entry)
                            if self._step_callback:
                                try:
                                    self._step_callback({
                                        "type": "step",
                                        "step": self.step_count,
                                        "tool": followup.step_entry["tool"],
                                        "params": followup.step_entry["params"],
                                        "result": followup.step_entry["result"],
                                        "auto": True,
                                    })
                                except Exception:
                                    pass

                    # If the tool failed, re-send the system prompt prefixed with
                    # "REMINDER: " as a user message so the LLM sees its own
                    # instructions and can self-correct.
                    tool_result = step_entry.get("result", {})
                    if not tool_result.get("success", True):
                        self.logger.info(
                            f"  Tool '{tool_name}' failed — injecting tool format reminder"
                        )
                        # Format reminder — tell the LLM how to call tools
                        self.messages.append({
                            "role": "user",
                            "content": (
                                f"REMINDER: The tool call format is flat JSON:\n"
                                '{{\n'
                                '  "tool": "<tool_name>",\n'
                                '  "<param_key>": "<param_value>",\n'
                                '  "rationale": "optional explanation"\n'
                                '}}\n'
                                "All parameters go at the top level \u2014 no \"params\" wrapper. "
                                "Please use a tool call to continue."
                            ),
                        })

                    # Log the step
                    self.step_history.append(step_entry)
                    # Sync step_history to the job state repo so tools like
                    # task_completed can check prior KB tool calls.
                    self._job_state_repo.append_step(self.job_id, step_entry)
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

                    # Re-inject any additional tool calls parsed from the
                    # same response (see the note at the top of the
                    # `if tool_calls:` block). They must run on subsequent
                    # steps, in order, before the model moves on — dropping
                    # them silently deadlocked KB-gated completions.
                    if _extra_tool_calls:
                        self.logger.info(
                            f"  Re-injecting {len(_extra_tool_calls)} additional "
                            f"tool call(s) from the same response: "
                            f"{[c[0] for c in _extra_tool_calls]}"
                        )
                        for _extra_name, _extra_params, _extra_rat in _extra_tool_calls:
                            _extra_obj = {"tool": _extra_name, **_extra_params}
                            if _extra_rat:
                                _extra_obj["rationale"] = _extra_rat
                            self.messages.append({
                                "role": "user",
                                "content": (
                                    "You emitted an additional tool call in your "
                                    "previous response, but only the first call "
                                    "was executed. Execute this pending call now "
                                    "— output ONLY this JSON object, nothing else:\n"
                                    f"{json.dumps(_extra_obj, indent=2)}"
                                ),
                            })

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
                # The reminder escalates in SPECIFICITY (never terminates):
                # 1st failure = plain format reminder; 2nd = name the actual
                # behaviour (prose before JSON); 3rd+ = demand a bare JSON
                # object and state the streak. The counter resets on any
                # successful tool execution.
                self._consecutive_no_tool_call += 1
                self.logger.warning(
                    f"No tool calls in response (step {self.step_count}, "
                    f"consecutive no_tool_call #{self._consecutive_no_tool_call}). "
                    f"Response preview: {response[:200]}"
                )
                _format_block = (
                    '{{\\n'
                    '  "tool": "<tool_name>",\\n'
                    '  "<param_key>": "<param_value>",\\n'
                    '  "rationale": "optional explanation"\\n'
                    '}}\\n'
                    "All parameters go at the top level — no \"params\" wrapper. "
                    "Please use a tool call to continue."
                )
                if self.llm.was_runaway:
                    # Distinguish the two runaway cuts: a pre-start cut
                    # (no validated tool-call start) means the model never
                    # got to work — tell it to start with the JSON. An
                    # in-flight cut (a call had started but never closed)
                    # means a long payload was abandoned mid-stream — tell
                    # it to restart the SAME call cleanly, not to continue
                    # the truncated stub, which would never parse.
                    _started = _has_valid_tool_call_start(response)
                    if _started:
                        self.logger.info(
                            "Runaway truncation of a started tool call "
                            f"(step {self.step_count}); asking LLM to restart it."
                        )
                        self.messages.append({
                            "role": "user",
                            "content": (
                                "Your previous response was cut off mid-tool-call: "
                                "you started a tool call but it never closed, so "
                                "nothing was executed. Restart the SAME tool call "
                                "from scratch as one complete JSON object — do "
                                "not continue the truncated text. If the payload "
                                "was very large, split the work into smaller "
                                "calls (e.g. write the file in parts with "
                                "edit_file) instead of one huge object.\n"
                                + _format_block
                            ),
                        })
                    else:
                        self.logger.info(
                            f"Runaway truncation detected (response >= {_RUNAWAY_CHAR_THRESHOLD} chars, "
                            "no valid tool call started). "
                            "Injecting runaway-specific format reminder."
                        )
                        # For runaway truncations: do NOT append the raw response
                        # (it's a truncated mess that only confuses the LLM).
                        # Instead, inject a clean reminder that tells the LLM it
                        # was cut off and needs to start over with a tool call.
                        self.messages.append({
                            "role": "user",
                            "content": (
                                "Your previous response was cut off — you produced more than "
                                f"{_RUNAWAY_CHAR_THRESHOLD} characters without starting a valid tool call. "
                                "The system truncated your response. "
                                "Output the JSON object FIRST — no preamble, no analysis, "
                                "no explanation before it. Put any reasoning in the "
                                "\"rationale\" field inside the JSON.\n"
                                + _format_block
                            ),
                        })
                elif self._consecutive_no_tool_call == 1:
                    self.messages.append({
                        "role": "assistant",
                        "content": "[MESSAGE WAS REDACTED]",
                    })
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "Your response did not include a tool call. "
                            "To take an action, you MUST output a tool call using this exact JSON format:\n"
                            + _format_block
                        ),
                    })
                elif self._consecutive_no_tool_call == 2:
                    self.messages.append({
                        "role": "assistant",
                        "content": "[MESSAGE WAS REDACTED]",
                    })
                    self.messages.append({
                        "role": "user",
                        "content": (
                            "⚠ You have now failed to emit a tool call twice in a row. "
                            "Your last response was prose/analysis with no JSON object. "
                            "Analysis does not advance the task — only tool calls do. "
                            "Output the JSON object FIRST, with nothing before it. "
                            "Put any reasoning in the \"rationale\" field inside the JSON.\n"
                            + _format_block
                        ),
                    })
                else:
                    self.messages.append({
                        "role": "assistant",
                        "content": "[MESSAGE WAS REDACTED]",
                    })
                    self.messages.append({
                        "role": "user",
                        "content": (
                            f"⚠ {self._consecutive_no_tool_call} consecutive responses without a tool call. "
                            "Your next response must be a BARE JSON object and nothing else — "
                            "no prose, no markdown fences, no preamble, no trailing text. "
                            "Start the response with '{' and end it with '}'. "
                            "If you are unsure what to do, call list_directory or read_file first.\n"
                            + _format_block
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
