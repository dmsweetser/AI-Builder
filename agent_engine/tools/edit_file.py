"""edit_file tool — targeted edits using line-number ranges.

The LLM reads files with line numbers (e.g. "1 | def foo():") and then
specifies which lines to replace with new content.
"""
import os
from typing import Any, Dict, List, Optional
from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine.security import ensure_under_root


def _to_int(val: Any, field: str, rev_idx: int) -> Optional[int]:
    """Convert a value to int, returning None on failure."""
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


class EditFileTool(BaseTool):
    name = "edit_file"
    description = (
        "Make a targeted edit to an existing file using line-number ranges. "
        "Read the file first to see line numbers, then specify revisions as "
        "an array of {line_start, line_end, content}. "
        "line_start and line_end are 1-indexed and inclusive. "
        "The content replaces lines line_start through line_end. "
        "Use read_file to get the file with line numbers before editing."
    )
    parameters = {
        "path": "string",
        "revisions": "array of {line_start, line_end, content} objects"
    }

    def execute(self, params: Dict[str, Any]) -> ToolResult:
        path = ensure_under_root(params["path"], self.root_dir)

        # Validate required parameters
        if "revisions" not in params or not params["revisions"]:
            return ToolResult(False, "", error="Missing required parameter 'revisions'. Provide an array of line-range edits: [{\"line_start\": 1, \"line_end\": 5, \"content\": \"new text\"}]. Use read_file first to see line numbers.")

        revisions = params["revisions"]
        if not isinstance(revisions, list) or len(revisions) == 0:
            return ToolResult(False, "", error="'revisions' must be a non-empty array of edit objects. Each object needs: line_start, line_end, content.")

        # Validate and convert each revision
        for i, rev in enumerate(revisions):
            if not isinstance(rev, dict):
                return ToolResult(False, "", error=f"Revision {i} is not an object. Each revision needs: line_start (int), line_end (int), content (string).")
            if "line_start" not in rev or "line_end" not in rev or "content" not in rev:
                return ToolResult(False, "", error=f"Revision {i} missing required fields. Each needs: line_start, line_end, content.")

            ls = _to_int(rev["line_start"], "line_start", i)
            le = _to_int(rev["line_end"], "line_end", i)
            if ls is None:
                return ToolResult(False, "", error=f"Revision {i}: line_start must be an integer.")
            if le is None:
                return ToolResult(False, "", error=f"Revision {i}: line_end must be an integer.")
            if ls < 1:
                return ToolResult(False, "", error=f"Revision {i}: line_start must be >= 1.")
            if le < ls:
                return ToolResult(False, "", error=f"Revision {i}: line_end ({le}) must be >= line_start ({ls}).")

            rev["line_start"] = ls
            rev["line_end"] = le
            rev["content"] = str(rev["content"])

        # Read the file
        if not os.path.isfile(path):
            return ToolResult(False, "", error=f"File not found: {params['path']}")

        try:
            with open(path, 'r', encoding='utf-8') as f:
                original_lines = f.readlines()
        except (OSError, PermissionError) as e:
            return ToolResult(False, "", error=f"Cannot read file: {e}")

        total_lines = len(original_lines)

        # Validate all line ranges against file size
        for i, rev in enumerate(revisions):
            if rev["line_start"] > total_lines:
                return ToolResult(False, "", error=f"Revision {i}: line_start={rev['line_start']} is beyond the file's {total_lines} lines. Re-read the file to see current line numbers.")
            if rev["line_end"] > total_lines:
                return ToolResult(False, "", error=f"Revision {i}: line_end={rev['line_end']} exceeds the file's {total_lines} lines. Re-read the file to see current line numbers.")

        # Apply edits from bottom to top to preserve line numbers
        content_lines = list(original_lines)  # working copy
        for rev in sorted(revisions, key=lambda r: r["line_start"], reverse=True):
            # Convert 1-indexed to 0-indexed
            start_idx = rev["line_start"] - 1
            end_idx = rev["line_end"]  # exclusive in 0-indexed

            # Replace lines[start_idx:end_idx] with new content
            new_lines = rev["content"].splitlines(keepends=True)
            if new_lines and not new_lines[-1].endswith('\n') and new_lines[-1]:
                new_lines[-1] += '\n'
            elif not new_lines and rev["content"] == '':
                new_lines = []

            content_lines[start_idx:end_idx] = new_lines

        # Write the new content
        new_content = ''.join(content_lines)
        original_content = ''.join(original_lines)

        if new_content == original_content:
            return ToolResult(False, "", error="The proposed edits would not change the file. Adjust the line ranges or content.")

        # Write atomically
        tmp_path = path + '.tmp_edit'
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                f.write(new_content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except OSError as e:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return ToolResult(False, "", error=f"Cannot write file: {e}")

        # Verify
        with open(path, 'r', encoding='utf-8') as f:
            written = f.read()
        if written != new_content:
            return ToolResult(False, "", error="File verification failed: written content does not match")

        return ToolResult(True, f"Edited {params['path']} ({len(revisions)} revision(s) applied)",
                          summary=f"Applied {len(revisions)} revision(s) to: {params['path']}")
