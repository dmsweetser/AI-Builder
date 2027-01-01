"""Context-aware message trimming and token estimation for the agent engine.

Design goals (in priority order):

1. **Never exceed the model context limit, if at all possible.**
   The budget handed to the trimmer is the *prompt* budget: the model's
   context window minus a reserve for the reply (``max_tokens`` sent to
   the endpoint) and a safety margin.  Token estimates are deliberately
   conservative (chars/3, not chars/4) so the estimate over-counts
   rather than under-counts.  A single message that alone exceeds the
   budget is truncated in place — the trimmer never gives up and sends
   an over-budget prompt.

2. **Preserve KV-cache contiguity for llama.cpp / local servers.**
   llama.cpp reuses the KV cache only for a *common prefix* of the
   prompt.  So trimming never edits, reorders, or inserts into the
   prefix of the conversation: it only ever drops whole messages from
   the *middle* (oldest first), keeping the system prompt and the
   leading history byte-identical, and keeping the recent tail
   verbatim.  Trimming is also *sticky*: once a message has been
   evicted it stays evicted (the engine keeps the trimmed list), so
   the prefix does not oscillate between calls.  No synthetic
   "summary" messages are injected — an injected note would shift
   every subsequent token and invalidate the whole cache.

3. **Deterministic, value-based eviction — no summarisation.**
   Eviction order is a pure function of the message list: lowest
   value first, ties broken by oldest first.  Nothing is rewritten,
   paraphrased, or summarised; a dropped message is simply gone from
   the prompt (the full record remains in ``steps.jsonl`` /
   ``step_history`` for audit and resume).  The same input always
   produces the same output.

Conversation shape the trimmer understands (see ``engine.py``):

* ``system`` — the system prompt (always kept).
* ``assistant`` — an LLM response; normally a single JSON tool call.
* ``user`` — either a genuine user instruction, an engine-injected
  reminder, or a tool result.  Tool results come in two shapes:

  - live runs: ``[TOOL_RESULT]\\n{json}\\n[TOOL_RESULT]`` where the
    JSON is the result dict (``success``/``content``/``error``) and
    the tool name is *not* in the payload — it is the ``"tool"`` of
    the immediately preceding assistant message;
  - resume reconstruction in ``app.py``:
    ``[TOOL RESULT for <name>]\\n...\\n[END TOOL RESULT]``.

  An assistant message and the tool result that answers it form a
  *pair*: they are evicted together, never split, so the model never
  sees a result without its call (or a call whose result vanished
  mid-pair in a way that breaks alternation).

The trimmer is pure: it never mutates its input list or the message
dicts inside it, and it returns a new list.
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------

# Conservative divisor.  English/code averages ~4 chars/token, but JSON
# punctuation, identifiers and minified-ish content tokenise much denser
# (often ~3 chars/token).  Over-estimating only trims a little early;
# under-estimating is what overflows the window.  Per-message overhead
# (role, separators, chat-template tokens) is added on top.
CHARS_PER_TOKEN = 3
MESSAGE_OVERHEAD_TOKENS = 4

# Reply reserve: the endpoint is called with max_tokens=8192 (see
# engine.py).  The prompt budget must leave room for that reply, or a
# "fitting" prompt still overflows the window once generation starts.
DEFAULT_OUTPUT_RESERVE_TOKENS = 8192
# Extra headroom for estimator error and chat-template overhead.
DEFAULT_SAFETY_MARGIN_TOKENS = 1024


def estimate_tokens(text: str) -> int:
    """Conservative token estimate for a raw string (~3 chars/token)."""
    if not text:
        return 0
    return max(1, len(text) // CHARS_PER_TOKEN)


def _content_text(content: Any) -> str:
    """Flatten a message ``content`` (str or multimodal list) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(part.get("text", ""))
            elif isinstance(part, str):
                parts.append(part)
        return " ".join(parts)
    if content is None:
        return ""
    return str(content)


def estimate_message_tokens(msg: Dict[str, Any]) -> int:
    """Estimate token count for a single conversation message."""
    return estimate_tokens(_content_text(msg.get("content", ""))) + MESSAGE_OVERHEAD_TOKENS


def total_context_tokens(messages: List[Dict[str, Any]]) -> int:
    """Sum token estimates across all messages."""
    return sum(estimate_message_tokens(m) for m in messages)


def prompt_budget(
    context_window: int,
    output_reserve: int = DEFAULT_OUTPUT_RESERVE_TOKENS,
    safety_margin: int = DEFAULT_SAFETY_MARGIN_TOKENS,
) -> int:
    """Prompt budget = context window minus reply reserve and margin.

    Returns 0 when ``context_window`` is 0 (unlimited / unknown), which
    callers treat as "do not trim".
    """
    if context_window <= 0:
        return 0
    return max(0, context_window - output_reserve - safety_margin)


# ---------------------------------------------------------------------------
# Message classification
# ---------------------------------------------------------------------------

# Tools whose results are bulk data the model can re-fetch cheaply.
LOW_VALUE_TOOLS = {
    "list_directory",
    "grep_code",
    "search_files",
    "read_file",
}

# Tools that can produce very large results and are the first eviction
# candidates once they are no longer recent.
HIGH_VOLUME_TOOLS = {
    "read_full_file",
    "decompile_jar",
}

# Tools whose results carry state the model cannot cheaply reconstruct
# (errors to fix, mutations to verify, user-facing turns).
HIGH_VALUE_TOOLS = {
    "task_completed",
    "respond_to_user",
    "request_user_input",
    "edit_file",
    "write_file",
    "delete_file",
    "check_syntax",
    "create_tool",
}

# Genuine user instructions / engine reminders that must survive.
_PROTECTED_USER_MARKERS = (
    "TASK INSTRUCTIONS",
    "CONTINUATION",
    "NEW USER INSTRUCTION",
    "PENDING TOOL APPROVAL",
    "USER RESPONSE",
    "REMINDER",
    "COMPLETION",
    "[COMPLETION]",
    "FORMAT ERROR",
    "STUCK:",
)

_TOOL_RESULT_RE = re.compile(r"\[TOOL RESULT for ([^\]]+)\]")
_TOOL_CALL_RE = re.compile(r'"tool"\s*:\s*"([^"]+)"')


def _is_system_message(msg: Dict[str, Any]) -> bool:
    return msg.get("role") == "system"


def _is_user_message(msg: Dict[str, Any]) -> bool:
    return msg.get("role") == "user"


def _is_assistant_message(msg: Dict[str, Any]) -> bool:
    return msg.get("role") == "assistant"


def _is_tool_result_message(msg: Dict[str, Any]) -> bool:
    """True for user messages carrying a tool result (either format)."""
    if msg.get("role") != "user":
        return False
    content = msg.get("content", "")
    if not isinstance(content, str):
        return False
    return "[TOOL_RESULT]" in content or "[TOOL RESULT for " in content


def _tool_name_from_result_content(content: str) -> Optional[str]:
    """Tool name embedded in a resume-format result, if present."""
    m = _TOOL_RESULT_RE.search(content)
    return m.group(1).strip() if m else None


def _tool_name_from_assistant_content(content: str) -> Optional[str]:
    """Tool name from an assistant message's JSON tool call, if any."""
    if not isinstance(content, str):
        return None
    m = _TOOL_CALL_RE.search(content)
    return m.group(1) if m else None


def _parse_tool_result_payload(content: str) -> Optional[Dict[str, Any]]:
    """Parse the JSON result dict inside a live-format ``[TOOL_RESULT]``.

    Returns None for the resume format or unparseable payloads.
    """
    if not isinstance(content, str):
        return None
    start = content.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(content)):
        ch = content[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(content[start:i + 1])
                except (json.JSONDecodeError, ValueError):
                    return None
                return obj if isinstance(obj, dict) else None
    return None


def _result_failed(content: str) -> bool:
    """True when a tool result reports failure (error / success=False).

    Failed results are high value: they are the model's only record of
    what went wrong and what it must fix next.
    """
    payload = _parse_tool_result_payload(content)
    if payload is not None:
        if payload.get("success") is False:
            return True
        if payload.get("error"):
            return True
        return False
    # Resume format: "Error: ..." prefix.
    return content.lstrip().startswith("[TOOL RESULT") and "\nError:" in content


def _is_protected_user_message(msg: Dict[str, Any]) -> bool:
    if _is_tool_result_message(msg):
        return False
    content = _content_text(msg.get("content", ""))
    return any(marker in content for marker in _PROTECTED_USER_MARKERS)


def _tool_name_for_result(messages: List[Dict[str, Any]], index: int) -> Optional[str]:
    """Resolve the tool name for the tool-result message at ``index``.

    Resume-format results carry the name inline.  Live-format results
    do not, so fall back to the immediately preceding assistant
    message's tool call (the engine always appends the assistant
    response directly before its result).
    """
    content = messages[index].get("content", "")
    if isinstance(content, str):
        name = _tool_name_from_result_content(content)
        if name:
            return name
    if index > 0 and _is_assistant_message(messages[index - 1]):
        return _tool_name_from_assistant_content(
            messages[index - 1].get("content", "")
        )
    return None


def _pair_start(messages: List[Dict[str, Any]], index: int) -> int:
    """Index of the first message of the unit containing ``index``.

    A tool result pairs with the assistant message directly before it;
    everything else is its own unit.
    """
    if _is_tool_result_message(messages[index]) and index > 0 \
            and _is_assistant_message(messages[index - 1]):
        return index - 1
    return index


# ---------------------------------------------------------------------------
# Value scoring (higher = keep longer).  Pure function of the message list.
# ---------------------------------------------------------------------------

def score_message(msg: Dict[str, Any], index: int, total: int) -> float:
    """Score a message for eviction priority (higher = more important).

    Kept for callers/tests that want a per-message ranking; the trimmer
    itself scores whole *units* (assistant+result pairs) via
    :func:`_score_unit`, which is the authoritative ordering.
    """
    if _is_system_message(msg):
        return 100.0
    if _is_tool_result_message(msg):
        return 40.0
    if _is_user_message(msg):
        return 90.0 if _is_protected_user_message(msg) else 75.0
    if _is_assistant_message(msg):
        return 80.0
    return 50.0


def _score_unit(
    messages: List[Dict[str, Any]],
    start: int,
    end: int,  # exclusive
    total: int,
) -> float:
    """Value of a unit (one message, or an assistant+result pair).

    Recency is the dominant term: the tail of the conversation is what
    the model is actively working from, and evicting it would also
    break the KV-cache prefix.  Tool class and failure state break
    ties among old units.
    """
    # Distance from the end, as a fraction.  The most recent unit is
    # ~1.0; the oldest is ~0.0.
    recency = 1.0 - (start / max(total, 1))

    if start == 0 and _is_system_message(messages[0]):
        return 100.0

    unit = messages[start:end]
    result_msg = unit[-1] if _is_tool_result_message(unit[-1]) else None
    if result_msg is not None:
        tool_name = _tool_name_for_result(messages, end - 1) or ""
        content = result_msg.get("content", "")
        if _result_failed(content if isinstance(content, str) else ""):
            base = 85.0
        elif tool_name in HIGH_VALUE_TOOLS:
            base = 70.0
        elif tool_name in HIGH_VOLUME_TOOLS:
            base = 25.0
        elif tool_name in LOW_VALUE_TOOLS:
            base = 35.0
        elif tool_name:
            base = 50.0
        else:
            base = 45.0
        return base + 20.0 * recency

    if _is_user_message(unit[0]):
        if _is_protected_user_message(unit[0]):
            return 90.0 + 10.0 * recency
        return 75.0 + 10.0 * recency
    if _is_assistant_message(unit[0]):
        # A bare assistant message (no result yet / prose): keep, but
        # below protected user instructions.
        return 60.0 + 20.0 * recency
    return 50.0 + 10.0 * recency


# ---------------------------------------------------------------------------
# Trimming
# ---------------------------------------------------------------------------

def _truncate_to_budget(
    messages: List[Dict[str, Any]],
    budget: int,
) -> List[Dict[str, Any]]:
    """Last resort: shrink a single over-budget message in place.

    Only used when the protected set (system + tail) alone exceeds the
    budget — i.e. one message is bigger than the whole window.  The
    system prompt is never truncated; the tail is truncated from the
    *end* of its content so the prefix (and any KV cache) is intact.
    """
    if total_context_tokens(messages) <= budget:
        return messages
    out = list(messages)
    # Work from the newest message backwards, leaving the system prompt
    # and the earliest messages untouched.
    for i in range(len(out) - 1, 0, -1):
        if total_context_tokens(out) <= budget:
            break
        content = out[i].get("content", "")
        if not isinstance(content, str) or not content:
            continue
        # Keep a head of the content that fits the remaining budget.
        # Reserve room for the truncation marker itself so the result
        # actually fits (the marker is ~12 tokens).
        others = total_context_tokens(out[:i] + out[i + 1:])
        room_tokens = max(0, budget - others - MESSAGE_OVERHEAD_TOKENS - 16)
        room_chars = room_tokens * CHARS_PER_TOKEN
        if room_chars < len(content):
            if room_chars <= 0:
                out[i] = {**out[i], "content": ""}
            else:
                out[i] = {
                    **out[i],
                    "content": content[:room_chars]
                    + "\n…[truncated to fit context window]",
                }
    return out


def trim_messages_to_context(
    messages: List[Dict[str, Any]],
    max_tokens: int,
    keep_last: int = 6,
    *,
    keep_prefix: int = 0,
) -> List[Dict[str, Any]]:
    """Trim ``messages`` to fit within ``max_tokens`` prompt tokens.

    ``max_tokens`` is the *prompt* budget (see :func:`prompt_budget`):
    the caller is responsible for reserving reply space.  Pass 0 for
    unlimited (returns the input unchanged).

    Rules, in order:

    1. The system prompt and the first ``keep_prefix`` messages are
       never touched — this is the KV-cache prefix.
    2. The last ``keep_last`` messages are never evicted (the active
       working set).  If the tail alone exceeds the budget, the newest
       message is truncated from its end instead.
    3. Middle units (assistant+result pairs, or single messages) are
       evicted lowest-value first; ties go to the oldest unit.  The
       ordering is a pure function of the input, so repeated calls on
       the same history are deterministic.
    4. No message is edited, reordered, or replaced with a summary.
       Eviction is deletion only; the record survives in
       ``steps.jsonl``.

    The input list and its dicts are not mutated.  Returns a new list.
    """
    if max_tokens <= 0 or len(messages) <= 2:
        return list(messages)

    if total_context_tokens(messages) <= max_tokens:
        return list(messages)

    n = len(messages)
    keep_last = max(0, min(keep_last, n))
    keep_prefix = max(0, min(keep_prefix, n))

    # Protected tail: last keep_last messages, but never let the tail
    # swallow the whole list (then there is nothing to evict).  The
    # tail is never evictable — if it alone exceeds the budget the
    # truncation fallback handles it instead.
    tail_start = n - keep_last if keep_last else n
    if tail_start <= 1:
        tail_start = max(1, n - 1) if n > 1 else n

    # Build evictable units in the middle region.  The system prompt
    # (index 0) is never evictable, regardless of keep_prefix.
    units: List[Tuple[int, int]] = []  # (start, end-exclusive)
    i = max(keep_prefix, 1 if _is_system_message(messages[0]) else keep_prefix)
    while i < tail_start:
        start = i
        # A result pairs with the assistant before it only when that
        # assistant is also in the evictable region.
        if _is_tool_result_message(messages[i]) and i > start \
                and _is_assistant_message(messages[i - 1]):
            start = i - 1
        end = i + 1
        if _is_assistant_message(messages[i]) and end < tail_start \
                and _is_tool_result_message(messages[end]):
            end += 1
        units.append((start, end))
        i = end

    # Lowest value first; oldest first on ties (deterministic).
    units.sort(key=lambda u: (_score_unit(messages, u[0], u[1], n), u[0]))

    evicted = set()
    current = total_context_tokens(messages)
    for start, end in units:
        if current <= max_tokens:
            break
        saved = sum(estimate_message_tokens(messages[j]) for j in range(start, end))
        evicted.update(range(start, end))
        current -= saved

    kept = [m for j, m in enumerate(messages) if j not in evicted]

    if total_context_tokens(kept) > max_tokens:
        # Protected set alone is over budget (e.g. a single huge
        # read_full_file in the tail).  Truncate rather than overflow.
        kept = _truncate_to_budget(kept, max_tokens)

    if evicted:
        logger.info(
            "Context trim: evicted %d messages (%d units), kept %d, "
            "estimated %d/%d prompt tokens",
            len(evicted), len(units), len(kept),
            total_context_tokens(kept), max_tokens,
        )
    return kept


def trim_excess_context(
    messages: List[Dict[str, Any]],
    max_tokens: int,
    keep_last: int = 10,
) -> List[Dict[str, Any]]:
    """Backwards-compatible alias for :func:`trim_messages_to_context`.

    Historically this was a second, divergent trimmer; it is now the
    same deterministic prefix-preserving trimmer with a larger tail.
    """
    return trim_messages_to_context(messages, max_tokens, keep_last=keep_last)


def estimate_context_usage(
    messages: List[Dict[str, Any]],
    max_tokens: int,
) -> Dict[str, Any]:
    """Estimate current prompt usage against a prompt budget.

    ``needs_trimming`` is True once usage reaches 80% of the budget,
    leaving headroom for the next tool result before the hard trim
    engages.  ``max_tokens`` <= 0 means unlimited.
    """
    total = total_context_tokens(messages)
    if max_tokens <= 0:
        return {
            "total_tokens": total,
            "max_tokens": max_tokens,
            "usage_percent": 0,
            "message_count": len(messages),
            "needs_trimming": False,
            "recommended_action": "Context budget is unlimited.",
        }
    pct = (total / max_tokens) * 100 if max_tokens > 0 else 0
    needs_trimming = pct >= 80
    return {
        "total_tokens": total,
        "max_tokens": max_tokens,
        "usage_percent": round(pct, 1),
        "message_count": len(messages),
        "needs_trimming": needs_trimming,
        "recommended_action": (
            "WARNING: Context is growing. Trimming is active."
            if needs_trimming
            else "Context usage is within acceptable range."
        ),
    }
