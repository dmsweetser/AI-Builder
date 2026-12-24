"""edit_file tool — targeted edits using line-number ranges.

The LLM reads files with line numbers (e.g. "1 | def foo():") and then
specifies which lines to replace with new content.
"""
import os
from typing import Any, Dict, List, Optional
from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine.security import ensure_under_root


def _to_int(val: Any, field: str) -> Optional[int]:
    """Convert a value to int, returning None on failure."""
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


class EditFileTool(BaseTool):
    name = "edit_file"
    description = (
        "Make a targeted edit to an existing file. "
        "Read the file first to see line numbers, then specify the edit "
        "using line_start, line_end, and content. "
        "line_start and line_end are 1-indexed and inclusive. "
        "The content replaces lines line_start through line_end. "
        "Use read_file to get the file with line numbers before editing."
    )
    parameters = {
        "path": "string",
        "line_start": "int",
        "line_end": "int",
        "content": "string"
    }

    def execute(self, params: Dict[str, Any]) -> ToolResult:
        path = ensure_under_root(params["path"], self.root_dir)

        # Build a single revision from flat params
        line_start_raw = params.get("line_start")
        line_end_raw = params.get("line_end")
        content_raw = params.get("content", "")

        if line_start_raw is None or line_end_raw is None:
            return ToolResult(False, "", error="Missing required parameters: line_start (int), line_end (int), content (string). Use read_file first to see line numbers.")

        ls = _to_int(line_start_raw, "line_start")
        le = _to_int(line_end_raw, "line_end")

        if ls is None:
            return ToolResult(False, "", error="line_start must be an integer.")
        if le is None:
            return ToolResult(False, "", error="line_end must be an integer.")
        if ls < 1:
            return ToolResult(False, "", error="line_start must be >= 1.")
        if le < ls:
            return ToolResult(False, "", error=f"line_end ({le}) must be >= line_start ({ls}).")

        content = str(content_raw)

        revisions = [{"line_start": ls, "line_end": le, "content": content}]

        # Read the file
        if not os.path.isfile(path):
            return ToolResult(False, "", error=f"File not found: {params['path']}")

        try:
            with open(path, 'r', encoding='utf-8') as f:
                original_lines = f.readlines()
        except (OSError, PermissionError) as e:
            return ToolResult(False, "", error=f"Cannot read file: {e}")

        total_lines = len(original_lines)

        # Validate line ranges against file size
        if ls > total_lines + 1:
            return ToolResult(False, "", error=f"line_start={ls} is beyond the file's {total_lines + 1} lines. Re-read the file to see current line numbers.")
        if le > total_lines + 1:
            return ToolResult(False, "", error=f"line_end={le} is beyond the file's {total_lines + 1} lines. Use line_end={total_lines + 1} to append.")

        # Apply the edit (bottom-to-top order; only one revision)
        content_lines = list(original_lines)
        start_idx = ls - 1
        end_idx = le  # exclusive in 0-indexed

        if ls == total_lines + 1:
            start_idx = total_lines
            end_idx = total_lines
        
        if le == total_lines + 1:
            end_idx = total_lines

        new_lines = content.splitlines(keepends=True)
        if new_lines and not new_lines[-1].endswith('\n') and new_lines[-1]:
            new_lines[-1] += '\n'
        elif not new_lines and content == '':
            new_lines = []

        content_lines[start_idx:end_idx] = new_lines

        # Write the new content
        new_content = ''.join(content_lines)
        original_content = ''.join(original_lines)

        if new_content == original_content:
            return ToolResult(False, "", error="The proposed edit would not change the file. Adjust the line ranges or content.")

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

        # Build revision context: show changed lines + N lines above/below
        context_lines = 3
        min_lines = 1
        max_lines = context_lines
        # Calculate line ranges for context
        context_parts = []
        for rev in revisions:
            ls = rev["line_start"]
            le = rev["line_end"]
            # Above context
            above_start = max(1, ls - context_lines)
            above_end = ls - 1
            # Below context
            below_start = le + 1
            below_end = min(total_lines, le + context_lines)
            
            if above_end >= above_start:
                context_parts.extend(
                    f"  {i+1:4d}| {original_lines[i]}" for i in range(above_start - 1, above_end)
                )
            # Mark changed lines
            for i in range(ls - 1, min(le, total_lines)):
                context_parts.append(f"  {i+1:4d}|>> {original_lines[i]}")
            if below_start <= below_end:
                context_parts.extend(
                    f"  {i+1:4d}| {original_lines[i]}" for i in range(below_start - 1, below_end)
                )
        
        context_text = "\n".join(context_parts)

        # Verify
        with open(path, 'r', encoding='utf-8') as f:
            written = f.read()
        if written != new_content:
            return ToolResult(False, "", error="File verification failed: written content does not match")

        return ToolResult(
            True, 
            f"Edited {params['path']}\n\n"
            f"--- REVISION CONTEXT ---\n{context_text}\n"
            f"--- END CONTEXT ---",
            summary=f"Applied edit to: {params['path']}")
