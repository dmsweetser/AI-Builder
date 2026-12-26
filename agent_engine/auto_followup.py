"""Deterministic auto-follow-up helpers for the agent engine.

After any file-modifying tool executes (or fails), the engine calls
these functions to perform deterministic verification steps.  This
removes the need for system-prompt instructions like
"always read the file after editing" — the engine does it for you.
"""

import json
import logging
import os
import time
from typing import Any, Dict, Optional

from agent_engine.tools.read_file import ReadFileTool
from agent_engine.tools.check_syntax import CheckSyntaxTool
from agent_engine.tools.base import ToolResult

logger = logging.getLogger(__name__)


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


def auto_verify_edit(path: str, root_dir: str) -> Optional[str]:
    """Verify an edit_file or write_file result and return a message for the LLM.

    Returns:
        None  — everything looks good
        str   — a message to feed back to the LLM (error or warning)
    """
    try:
        if not os.path.isfile(path):
            return (
                f"⚠ FILE MISSING after edit: '{path}' no longer exists. "
                f"Check if it was accidentally deleted or moved."
            )

        # 1. Syntax check (Python, and structural for others)
        syn = CheckSyntaxTool(root_dir).execute({"path": path})
        if not syn.success:
            return (
                f"⚠ SYNTAX ERROR after edit to '{path}':\n{syn.content}"
            )

        # 2. Duplicate content block detection (edit_file specific)
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        seen_windows: Dict[str, int] = {}
        dup_count = 0
        for i in range(len(lines) - 4):
            window = '|'.join(lines[i:i + 5])
            seen_windows.setdefault(window, 0)
            seen_windows[window] += 1
            if seen_windows[window] >= 3:
                dup_count += 1

        if dup_count > 0:
            return (
                f"⚠ EDIT VERIFICATION FAILED for '{path}': "
                f"file has {dup_count} duplicated content sections "
                f"(repeated 5-line blocks). Total lines: {len(lines)}. "
                f"Call read_file to see the current state, then fix duplicates."
            )

        return None  # all good
    except Exception as e:
        logger.warning(f"  auto_verify_edit exception for '{path}': {e}")
        return None


def build_auto_followup_messages(
    tool_name: str,
    params: Dict[str, Any],
    result: Any,
    root_dir: str,
) -> list:
    """Build deterministic follow-up messages after a tool execution.

    This replaces system-prompt instructions with engine-enforced
    verification.  Returns a list of user-message dicts to append
    to the conversation.

    Args:
        tool_name: The tool that just executed.
        params: The parameters passed to the tool.
        result: The ToolResult (or None on exception).
        root_dir: Project root directory.

    Returns:
        List of {"role": "user", "content": "..."} dicts.
    """
    messages: list = []

    # --- File-modifying tools on success: auto-verify ---
    if tool_name in ("edit_file", "write_file") and result is not None and result.success:
        edit_path = params.get("path", "")
        if not edit_path:
            return messages

        # Run deterministic verification
        verify_msg = auto_verify_edit(edit_path, root_dir)
        if verify_msg:
            messages.append({"role": "user", "content": verify_msg})
            return messages  # LLM must fix before proceeding

        # Auto-read the file so the LLM has fresh line numbers
        content = auto_read_file(edit_path, root_dir)
        if content:
            messages.append({
                "role": "user",
                "content": (
                    f"[AUTO] File re-read after successful {tool_name}:\n"
                    f"```\n{content}\n```"
                ),
            })

    # --- File-modifying tools on failure: auto-read current state ---
    elif tool_name in ("edit_file", "write_file") and (result is None or not result.success):
        edit_path = params.get("path", "")
        if not edit_path:
            return messages

        error_msg = ""
        if result and result.error:
            error_msg = f"  Tool error: {result.error}"

        # Read the file to give the LLM current line numbers
        content = auto_read_file(edit_path, root_dir)
        if content:
            messages.append({
                "role": "user",
                "content": (
                    f"⚠ {tool_name} FAILED{error_msg}\n"
                    f"[AUTO] Re-read file with current line numbers:\n"
                    f"```\n{content}\n```"
                ),
            })
        else:
            messages.append({
                "role": "user",
                "content": f"⚠ {tool_name} FAILED{error_msg}. File may not exist — check the path and try again."
            })

    # --- delete_file on success: auto-verify deletion ---
    elif tool_name == "delete_file" and result is not None and result.success:
        del_path = params.get("path", "")
        if del_path and not os.path.exists(del_path):
            messages.append({
                "role": "user",
                "content": f"[AUTO] Verified: '{del_path}' has been deleted."
            })

    # --- delete_file on failure: auto-read to check state ---
    elif tool_name == "delete_file" and (result is None or not result.success):
        del_path = params.get("path", "")
        error_msg = ""
        if result and result.error:
            error_msg = f"  Tool error: {result.error}"

        if del_path and os.path.exists(del_path):
            content = auto_read_file(del_path, root_dir)
            if content:
                messages.append({
                    "role": "user",
                    "content": (
                        f"⚠ delete_file FAILED{error_msg}\n"
                        f"File still exists. Current content:\n"
                        f"```\n{content}\n```"
                    ),
                })
        else:
            messages.append({
                "role": "user",
                "content": f"⚠ delete_file FAILED{error_msg}. File may already be gone — try list_directory to check."
            })

    return messages
