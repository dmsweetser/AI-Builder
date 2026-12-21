"""Context-aware message trimming and token estimation for the agent engine.

Provides deterministic context trimming that:
1. Estimates tokens in the current conversation.
2. Trims low-value messages (tool results, directory listings, old files)
   while preserving the last N messages verbatim.
3. Respects a per-job max_context_tokens budget.
"""

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------

def estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token for English/code."""
    return max(1, len(text) // 4)


def estimate_message_tokens(msg: Dict[str, Any]) -> int:
    """Estimate token count for a single conversation message."""
    content = msg.get("content", "")
    if isinstance(content, list):
        # Multi-modal: sum text parts
        content = " ".join(
            p.get("text", "") for p in content if p.get("type") == "text"
        )
    return estimate_tokens(content)


def total_context_tokens(messages: List[Dict[str, Any]]) -> int:
    """Sum token estimates across all messages."""
    return sum(estimate_message_tokens(m) for m in messages)


# ---------------------------------------------------------------------------
# Message value scoring (higher = more important)
# ---------------------------------------------------------------------------

# Tools whose results are considered "low value" for context purposes.
LOW_VALUE_TOOLS = {
    "list_directory",
    "grep_code",
    "search_files",
    "read_file",
}

# Tools that can produce very large results and should be aggressively trimmed.
HIGH_VOLUME_TOOLS = {
    "read_full_file",
    "decompile_jar",
}

# Threshold: a tool result shorter than this is considered "small" and
# eligible for summarisation during trimming.
SMALL_RESULT_THRESHOLD = 5000

# Threshold for "very large" results that should be trimmed more aggressively.
LARGE_RESULT_THRESHOLD = 20000


def _is_system_message(msg: Dict[str, Any]) -> bool:
    return msg.get("role") == "system"


def _is_user_message(msg: Dict[str, Any]) -> bool:
    return msg.get("role") == "user"


def _is_assistant_message(msg: Dict[str, Any]) -> bool:
    return msg.get("role") == "assistant"


def _is_tool_result(msg: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """Return (is_tool_result, tool_name)."""
    content = msg.get("content", "")
    if isinstance(content, str) and "[TOOL_RESULT]" in content:
        # Try to extract tool name from content
        try:
            data = json.loads(content)
            # It's a JSON string
            pass
        except (json.JSONDecodeError, TypeError):
            pass
        # Look for tool name in the content
        for prefix in ["[TOOL_RESULT]", "[TOOL RESULT for "]:
            if prefix in content:
                return True, None
        return True, None
    return False, None


def _extract_tool_name_from_content(content: str) -> Optional[str]:
    """Extract the tool name from a tool result message content."""
    if not isinstance(content, str):
        return None
    import re
    # Match "[TOOL RESULT for tool_name]"
    m = re.search(r'\[TOOL_RESULT for ([^\]]+)\]', content)
    if m:
        return m.group(1)
    # Match "[TOOL_RESULT]\n{...tool...}" — the JSON may be on the next line(s)
    # Try parsing the whole content as JSON first (some callers wrap the entire tool result in JSON)
    try:
        obj = json.loads(content.strip())
        if isinstance(obj, dict) and 'tool' in obj:
            return obj['tool']
    except (json.JSONDecodeError, IndexError, ValueError):
        pass
    # Try finding a JSON object embedded in the content
    json_start = content.find('{')
    if json_start >= 0:
        try:
            # Find the matching closing brace
            depth = 0
            in_string = False
            escape = False
            for i in range(json_start, len(content)):
                ch = content[i]
                if in_string:
                    if escape:
                        escape = False
                        continue
                    if ch == '\\':
                        escape = True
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
                            obj = json.loads(content[json_start:i+1])
                            if isinstance(obj, dict) and 'tool' in obj:
                                return obj['tool']
                            break
        except (json.JSONDecodeError, IndexError, ValueError):
            pass
    return None


def _is_small_result(msg: Dict[str, Any]) -> bool:
    """Check if a tool result is small enough to be summarised."""
    content = msg.get("content", "")
    if isinstance(content, str):
        return len(content) < SMALL_RESULT_THRESHOLD
    return False


def _is_old_message(msg: Dict[str, Any], index: int, total: int) -> bool:
    """Check if a message is in the older portion of the conversation."""
    # Messages in the first 50% are considered "old"
    return index < (total * 0.5)


def score_message(msg: Dict[str, Any], index: int, total: int) -> float:
    """Score a message for importance (higher = more important, less likely to trim).

    Scoring:
    - System messages: 100 (never trim)
    - User messages with instructions/continuation: 90
    - User messages that are tool results: 10-55 depending on tool
    - Assistant messages (LLM reasoning): 80
    - task_completed results: 70
    - Tool results (low value): 20-40 depending on size
    - Old messages get a small penalty
    """
    if _is_system_message(msg):
        return 100.0

    # Tool results are wrapped in user messages — check first
    is_result, _ = _is_tool_result(msg)
    if is_result:
        tool_name = _extract_tool_name_from_content(msg.get("content", "")) or ""
        content = msg.get("content", "")
        content_len = len(content) if isinstance(content, str) else 0

        # task_completed and high-value tools
        if "task_completed" in tool_name:
            return 70.0
        if "respond_to_user" in tool_name or "request_user_input" in tool_name:
            return 65.0
        if "edit_file" in tool_name or "write_file" in tool_name:
            return 55.0
        if "check_syntax" in tool_name:
            return 50.0

        # High-volume tools (read_full_file, decompile_jar) — aggressive penalty
        if tool_name in HIGH_VOLUME_TOOLS:
            base = 10.0 if content_len > LARGE_RESULT_THRESHOLD else 15.0
            if _is_old_message(msg, index, total):
                base -= 5.0
            return base

        # Low-value tools
        if tool_name in LOW_VALUE_TOOLS:
            base = 20.0 if content_len < SMALL_RESULT_THRESHOLD else 35.0
            # Extra penalty for old messages
            if _is_old_message(msg, index, total):
                base -= 10.0
            return base
        # Default tool result
        return 40.0

    if _is_user_message(msg):
        content = msg.get("content", "")
        # User messages with task instructions, continuation, or system reminders are high value
        if any(kw in content for kw in ["TASK INSTRUCTIONS", "CONTINUATION", "NEW USER INSTRUCTION",
                                         "PENDING TOOL APPROVAL", "USER RESPONSE",
                                         "REMINDER", "COMPLETION"]):
            return 90.0
        return 75.0
    if _is_assistant_message(msg):
        return 80.0

    return 50.0  # Fallback


# ---------------------------------------------------------------------------
# Trimming
# ---------------------------------------------------------------------------


def trim_messages_to_context(
    messages: List[Dict[str, Any]],
    max_tokens: int,
    keep_last: int = 6,
) -> List[Dict[str, Any]]:
    """Trim messages to fit within max_tokens budget.

    Strategy:
    1. Always preserve system prompt.
    2. Always keep the last N messages verbatim (keep_last).
    3. Score remaining messages and remove lowest-scoring ones first
       until we're under the budget.
    4. Summarise removed tool results into short notes rather than
       dropping them entirely (preserves the fact that they happened).

    Args:
        messages: The conversation messages list.
        max_tokens: Maximum token budget. 0 = unlimited.
        keep_last: Number of most recent messages to always keep verbatim.

    Returns:
        Trimmed messages list.
    """
    if max_tokens <= 0:
        return messages

    if len(messages) <= 2:
        return messages

    # Calculate total tokens
    current_tokens = total_context_tokens(messages)
    if current_tokens <= max_tokens:
        return messages

    # Always keep system prompt and last N messages
    system_idx = 0 if messages and messages[0].get("role") == "system" else -1
    keep_indices = set()

    if system_idx >= 0:
        keep_indices.add(system_idx)

    # Keep last N messages
    keep_count = min(keep_last, len(messages))
    for i in range(len(messages) - keep_count, len(messages)):
        keep_indices.add(i)

    # Score remaining messages
    scored = []
    for i, msg in enumerate(messages):
        if i in keep_indices:
            continue
        s = score_message(msg, i, len(messages))
        scored.append((i, s, msg))

    # Sort by score ascending (lowest first = trim these first)
    scored.sort(key=lambda x: x[1])

    # Remove lowest-scoring messages until under budget
    # Replace removed tool results with a short summary note
    removed_summaries = []  # (index, summary_text)
    trim_candidates = list(scored)  # work on a copy

    for idx, score, msg in trim_candidates:
        if total_context_tokens(messages) <= max_tokens:
            break

        content = msg.get("content", "")
        tool_name = _extract_tool_name_from_content(content) or ""

        # For tool results, replace with a summary instead of dropping
        if _is_tool_result(msg)[0] and tool_name:
            summary = f"[TRIMMED: {tool_name} result was removed to save context]"
            messages[idx] = {
                "role": "user",
                "content": summary,
            }
            removed_summaries.append((idx, summary))
        else:
            # For non-tool messages, mark for removal
            pass  # handled below

    # Build a set of indices to remove
    remove_indices = set()
    for idx, score, msg in trim_candidates:
        content = msg.get("content", "")
        tool_name = _extract_tool_name_from_content(content) or ""
        if not (_is_tool_result(msg)[0] and tool_name):
            remove_indices.add(idx)

    messages = [m for i, m in enumerate(messages) if i not in remove_indices]

    logger.info(
        f"Context trim: removed {len(removed_summaries)} tool results, "
        f"kept {len(messages)} messages, estimated tokens: "
        f"{total_context_tokens(messages)} / {max_tokens}"
    )

    return messages


def trim_excess_context(
    messages: List[Dict[str, Any]],
    max_tokens: int,
    keep_last: int = 10,
) -> List[Dict[str, Any]]:
    """Aggressively trim messages to fit within budget.

    Like trim_messages_to_context but always trims (even if under budget)
    to aggressively reduce context size. Used as a pre-call safety net
    when context is dangerously large.

    This specifically targets high-volume tool results (read_full_file,
    decompile_jar) which are the biggest context consumers.
    """
    if max_tokens <= 0:
        return messages

    if len(messages) <= 2:
        return messages

    # Always keep system prompt and last N messages
    system_idx = 0 if messages and messages[0].get("role") == "system" else -1
    keep_indices = set()

    if system_idx >= 0:
        keep_indices.add(system_idx)

    # Keep last N messages
    keep_count = min(keep_last, len(messages))
    for i in range(len(messages) - keep_count, len(messages)):
        keep_indices.add(i)

    # Score and sort all non-kept messages
    scored = []
    for i, msg in enumerate(messages):
        if i in keep_indices:
            continue
        s = score_message(msg, i, len(messages))
        scored.append((i, s, msg))

    scored.sort(key=lambda x: x[1])

    # Remove lowest-scoring messages until under budget
    for idx, score, msg in scored:
        if total_context_tokens(messages) <= max_tokens:
            break

        content = msg.get("content", "")
        tool_name = _extract_tool_name_from_content(content) or ""

        if _is_tool_result(msg)[0] and tool_name:
            messages[idx] = {
                "role": "user",
                "content": f"[TRIMMED: {tool_name} result was removed to save context]",
            }
        else:
            pass  # mark for removal below

    remove_indices = set()
    for idx, score, msg in scored:
        content = msg.get("content", "")
        tool_name = _extract_tool_name_from_content(content) or ""
        if not (_is_tool_result(msg)[0] and tool_name):
            remove_indices.add(idx)

    messages = [m for i, m in enumerate(messages) if i not in remove_indices]

    return messages


def estimate_context_usage(
    messages: List[Dict[str, Any]],
    max_tokens: int,
) -> Dict[str, Any]:
    """Estimate current context usage as a percentage of budget.

    Returns a dict with:
    - total_tokens: estimated total tokens
    - max_tokens: the budget
    - usage_percent: percentage of budget used (0-100)
    - message_count: number of messages
    - is_over_half: True if usage exceeds 40% (trigger point for trimming)
    - recommended_action: string suggestion
    """
    if max_tokens <= 0:
        return {
            "total_tokens": total_context_tokens(messages),
            "max_tokens": max_tokens,
            "usage_percent": 0,
            "message_count": len(messages),
            "is_over_half": False,
            "recommended_action": "Context budget is unlimited.",
        }

    total = total_context_tokens(messages)
    pct = (total / max_tokens) * 100 if max_tokens > 0 else 0
    # Trigger trimming at 40% (was 50%) to give the LLM more room before overflow
    over_half = pct >= 40
    over_80 = pct >= 80

    if over_80:
        action = "CRITICAL: Context is near overflow. Trimming is active."
    elif over_half:
        action = "WARNING: Context is growing. Trimming is active."
    else:
        action = "Context usage is within acceptable range."

    return {
        "total_tokens": total,
        "max_tokens": max_tokens,
        "usage_percent": round(pct, 1),
        "message_count": len(messages),
        "is_over_half": over_half,
        "recommended_action": action,
    }
