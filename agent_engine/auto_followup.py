"""Deterministic auto-follow-up helpers for the agent engine.

After any file-modifying tool executes (or fails), the engine calls
these functions to perform deterministic verification steps.  This
removes the need for system-prompt instructions like
"always read the file after editing" — the engine does it for you.

The syntax check after ``edit_file`` / ``write_file`` is surfaced as a
normal part of the tool flow: the engine injects an assistant message
requesting ``check_syntax`` and then a user ``[TOOL_RESULT]`` message
with the real result, exactly as if the LLM had made the call itself.
The follow-up also produces a ``step_entry`` so it appears in
``step_history``, ``steps.jsonl``, and the UI step stream.
"""

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from agent_engine.tools.read_file import ReadFileTool
from agent_engine.tools.check_syntax import CheckSyntaxTool
from agent_engine.tools.base import ToolResult

logger = logging.getLogger(__name__)


@dataclass
class FollowUp:
    """One deterministic follow-up step produced after a tool execution.

    ``messages`` are appended to the conversation in order.  For a
    tool-shaped follow-up (e.g. the automatic ``check_syntax``) this is
    an assistant request followed by a user ``[TOOL_RESULT]`` — the
    same shape a real LLM tool call produces.  ``step_entry`` (when
    present) is recorded in step history / persisted / streamed to the
    UI exactly like a normal tool step.
    """

    messages: List[Dict[str, Any]] = field(default_factory=list)
    step_entry: Optional[Dict[str, Any]] = None
    was_failure: bool = False


def _tool_result_entry(step: int, tool_name: str, params: Dict[str, Any],
                       result: Optional[ToolResult], rationale: str = "") -> Dict[str, Any]:
    """Build a step_entry with the same shape as the engine's normal path."""
    entry: Dict[str, Any] = {
        "step": step,
        "tool": tool_name,
        "params": params,
        "timestamp": time.time(),
        "auto": True,
    }
    if rationale:
        entry["rationale"] = rationale
    if result is None:
        entry["result"] = {
            "success": False,
            "content": "",
            "error": "Tool execution was interrupted",
        }
    else:
        r = result.to_dict()
        r.setdefault("success", False)
        r.setdefault("content", "")
        r.setdefault("error", "")
        entry["result"] = r
    return entry


def _tool_call_messages(tool_name: str, params: Dict[str, Any],
                        result: Optional[ToolResult], rationale: str = "") -> List[Dict[str, Any]]:
    """Build the assistant-request + user-[TOOL_RESULT] message pair.

    Mirrors what the engine appends for a real LLM tool call: an
    assistant message containing the flat-JSON tool call, then a user
    message wrapping the result dict in ``[TOOL_RESULT]`` markers.
    """
    call: Dict[str, Any] = {"tool": tool_name}
    call.update(params)
    if rationale:
        call["rationale"] = rationale
    if result is None:
        result_dict = {"success": False, "content": "", "error": "Tool execution was interrupted"}
    else:
        result_dict = result.to_dict()
    return [
        {"role": "assistant", "content": json.dumps(call, indent=2)},
        {
            "role": "user",
            "content": f"[TOOL_RESULT]\n{json.dumps(result_dict, indent=2)}\n[TOOL_RESULT]",
        },
    ]


def auto_read_file(path: str, root_dir: str) -> str:
    """Read a file with line numbers for the LLM.

    Returns the formatted text content (empty string on error).
    """
    try:
        rf = ReadFileTool(root_dir)
        result = rf.execute({"path": path})
        if result.success:
            return result.content or ""
        logger.warning(f"  auto_read_file failed for '{path}': {result.error}")
        return ""
    except Exception as e:
        logger.warning(f"  auto_read_file exception for '{path}': {e}")
        return ""


def _duplicate_block_count(path: str) -> int:
    """Count repeated 5-line windows (edit_file duplication guard)."""
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()
    seen_windows: Dict[str, int] = {}
    dup_count = 0
    for i in range(len(lines) - 4):
        window = "|".join(lines[i:i + 5])
        seen_windows.setdefault(window, 0)
        seen_windows[window] += 1
        if seen_windows[window] >= 3:
            dup_count += 1
    return dup_count


def _syntax_check_followup(edit_path: str, root_dir: str, step: int,
                           origin_tool: str) -> Optional[FollowUp]:
    """Run check_syntax and shape it as a normal tool step.

    Returns None when the file type is unsupported (nothing to check)
    or when the check itself raised unexpectedly — in that case the
    edit stands on its own result rather than failing spuriously.
    """
    if not CheckSyntaxTool.is_supported(edit_path):
        return None
    try:
        result = CheckSyntaxTool(root_dir).execute({"path": edit_path})
    except Exception as e:
        logger.warning(f"  auto check_syntax exception for '{edit_path}': {e}")
        return None
    rationale = f"Automatic syntax verification after {origin_tool}."
    return FollowUp(
        messages=_tool_call_messages("check_syntax", {"path": edit_path}, result, rationale),
        step_entry=_tool_result_entry(step, "check_syntax", {"path": edit_path}, result, rationale),
        was_failure=not result.success,
    )


def run_auto_followups(tool_name: str, params: Dict[str, Any],
                       result: Any, root_dir: str, step: int = 0,
                       enabled_tools: Optional[Any] = None) -> List[FollowUp]:
    """Build deterministic follow-ups after a tool execution.

    Args:
        tool_name: The tool that just executed.
        params: The parameters passed to the tool.
        result: The ToolResult (or None on exception/interrupt).
        root_dir: Project root directory.
        step: Current engine step number (follow-ups share it and are
            marked ``"auto": True`` so they don't consume step budget).
        enabled_tools: Optional set of enabled tool names.  When given
            and ``check_syntax`` is not in it, the automatic syntax
            check is skipped (the user disabled the tool).

    Returns:
        List of FollowUp objects.  The engine appends their messages
        to the conversation, records their step entries, and streams
        them to the UI.
    """
    followups: List[FollowUp] = []

    # --- File-modifying tools on success: syntax check + re-read ---
    if tool_name in ("edit_file", "write_file") and result is not None and result.success:
        edit_path = params.get("path", "")
        if not edit_path:
            return followups

        # Resolve relative to the project root — params carry the
        # LLM-facing relative path, not a CWD-relative one.
        abs_path = edit_path if os.path.isabs(edit_path) else os.path.join(root_dir, edit_path)
        if not os.path.isfile(abs_path):
            followups.append(FollowUp(
                messages=[{"role": "user", "content": (
                    f"⚠ FILE MISSING after edit: '{edit_path}' no longer exists. "
                    f"Check if it was accidentally deleted or moved."
                )}],
                was_failure=True,
            ))
            return followups

        # 1. Automatic check_syntax, surfaced as a normal tool step.
        syntax_enabled = enabled_tools is None or "check_syntax" in enabled_tools
        if syntax_enabled:
            syntax_followup = _syntax_check_followup(edit_path, root_dir, step, tool_name)
            if syntax_followup is not None:
                followups.append(syntax_followup)

        # 2. Duplicate content block detection (edit_file specific)
        try:
            dup_count = _duplicate_block_count(abs_path)
        except Exception as e:
            logger.warning(f"  duplicate-block check exception for '{edit_path}': {e}")
            dup_count = 0
        if dup_count > 0:
            with open(abs_path, "r", encoding="utf-8") as f:
                total_lines = len(f.readlines())
            followups.append(FollowUp(
                messages=[{"role": "user", "content": (
                    f"⚠ EDIT VERIFICATION FAILED for '{edit_path}': "
                    f"file has {dup_count} duplicated content sections "
                    f"(repeated 5-line blocks). Total lines: {total_lines}. "
                    f"Call read_file to see the current state, then fix duplicates."
                )}],
                was_failure=True,
            ))
            return followups

        # 3. Auto-read the file so the LLM has fresh line numbers
        content = auto_read_file(edit_path, root_dir)
        if content:
            followups.append(FollowUp(messages=[{
                "role": "user",
                "content": (
                    f"[AUTO] File re-read after successful {tool_name}:\n"
                    f"```\n{content}\n```"
                ),
            }]))

    # --- File-modifying tools on failure: auto-read current state ---
    elif tool_name in ("edit_file", "write_file") and (result is None or not result.success):
        edit_path = params.get("path", "")
        if not edit_path:
            return followups

        error_msg = ""
        if result and result.error:
            error_msg = f"  Tool error: {result.error}"

        content = auto_read_file(edit_path, root_dir)
        if content:
            followups.append(FollowUp(messages=[{
                "role": "user",
                "content": (
                    f"⚠ {tool_name} FAILED{error_msg}\n"
                    f"The file was NOT changed. Fix the problem using the "
                    f"current content below — for edit_file, prefer "
                    f"content-anchored mode (old_text copied exactly from "
                    f"the lines below, new_text as its replacement) over "
                    f"line numbers, and do not retry the same replacement.\n"
                    f"[AUTO] Re-read file with current line numbers:\n"
                    f"```\n{content}\n```"
                ),
            }], was_failure=True))
        else:
            followups.append(FollowUp(messages=[{
                "role": "user",
                "content": f"⚠ {tool_name} FAILED{error_msg}. File may not exist — check the path and try again.",
            }], was_failure=True))

    # --- delete_file on success: auto-verify deletion ---
    elif tool_name == "delete_file" and result is not None and result.success:
        del_path = params.get("path", "")
        if del_path and not os.path.exists(del_path):
            followups.append(FollowUp(messages=[{
                "role": "user",
                "content": f"[AUTO] Verified: '{del_path}' has been deleted.",
            }]))

    # --- delete_file on failure: auto-read to check state ---
    elif tool_name == "delete_file" and (result is None or not result.success):
        del_path = params.get("path", "")
        error_msg = ""
        if result and result.error:
            error_msg = f"  Tool error: {result.error}"

        if del_path and os.path.exists(del_path):
            content = auto_read_file(del_path, root_dir)
            if content:
                followups.append(FollowUp(messages=[{
                    "role": "user",
                    "content": (
                        f"⚠ delete_file FAILED{error_msg}\n"
                        f"File still exists. Current content:\n"
                        f"```\n{content}\n```"
                    ),
                }], was_failure=True))
        else:
            followups.append(FollowUp(messages=[{
                "role": "user",
                "content": f"⚠ delete_file FAILED{error_msg}. File may already be gone — try list_directory to check.",
            }], was_failure=True))

    return followups


# Backwards-compatible alias: older callers expected a list of message
# dicts.  Prefer run_auto_followups() for the full FollowUp objects.
def build_auto_followup_messages(tool_name: str, params: Dict[str, Any],
                                 result: Any, root_dir: str) -> list:
    """Return just the follow-up message dicts (legacy helper)."""
    messages: list = []
    for followup in run_auto_followups(tool_name, params, result, root_dir):
        messages.extend(followup.messages)
    return messages
