"""edit_file tool — targeted edits using line-number ranges.

The LLM reads files with line numbers (e.g. "1 | def foo():") and then
specifies which lines to replace with new content.

Key contract:
  - line_start / line_end are 1-indexed, inclusive.
  - The replacement content can have MORE or FEWER lines than the
    original range — the tool handles this transparently.
  - After a successful edit the tool returns a revision context that
    shows the NEW content with updated line numbers, so the LLM can
    update its mental map of the file.
"""
import hashlib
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
        "The replacement content may have MORE or FEWER lines than the "
        "original range — the tool handles this automatically. "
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

        # Read the file
        if not os.path.isfile(path):
            return ToolResult(False, "", error=f"File not found: {params['path']}")

        try:
            with open(path, 'r', encoding='utf-8') as f:
                original_lines = f.readlines()
        except (OSError, PermissionError) as e:
            return ToolResult(False, "", error=f"Cannot read file: {e}")

        total_lines = len(original_lines)

        # --- Validate line ranges ---
        # Append: line_start == total_lines + 1 is valid (insert at end).
        # le must not exceed total_lines + 1 (for append) or total_lines (normal).
        if ls > total_lines + 1:
            return ToolResult(False, "", error=f"line_start={ls} is beyond the file's {total_lines} lines. Re-read the file to see current line numbers.")
        if ls == total_lines + 1:
            # Append mode: le can be total_lines + 1 (no-op range at end)
            if le > total_lines + 1:
                return ToolResult(False, "", error=f"line_end={le} is beyond the file's {total_lines} lines. Use line_start={total_lines + 1}, line_end={total_lines + 1} to append after the last line.")
        else:
            # Normal replace: le must be <= total_lines
            if le > total_lines:
                return ToolResult(False, "", error=f"line_end={le} is beyond the file's {total_lines} lines. Use line_start={total_lines + 1} to append after the last line.")

        # --- Compute 0-indexed slice boundaries ---
        if ls == total_lines + 1:
            # Append: empty slice at the end
            start_idx = total_lines
            end_idx = total_lines
        else:
            start_idx = ls - 1
            end_idx = le  # exclusive in 0-indexed

        # --- Build replacement lines ---
        new_lines = content.splitlines(keepends=True)
        # Ensure every line ends with \n (files should end with newline)
        if new_lines and not new_lines[-1].endswith('\n') and new_lines[-1]:
            new_lines[-1] += '\n'
        elif not new_lines and content == '':
            new_lines = []

        # --- Apply the edit ---
        content_lines = list(original_lines)
        content_lines[start_idx:end_idx] = new_lines

        # --- Write atomically ---
        new_content = ''.join(content_lines)
        original_content = ''.join(original_lines)

        if new_content == original_content:
            return ToolResult(False, "", error="The proposed edit would not change the file. Adjust the line ranges or content.")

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

        # --- Verify written content ---
        with open(path, 'r', encoding='utf-8') as f:
            written = f.read()
        if written != new_content:
            return ToolResult(False, "", error="File verification failed: written content does not match")

        # --- Build revision context for the LLM ---
        revision_context = self._build_revision_context(
            original_lines, new_lines, ls, le, total_lines, content
        )
        # Content hash lets the LLM verify the file hasn't changed since the last read
        content_hash = hashlib.sha256(new_content.encode()).hexdigest()[:12]
        new_total = total_lines - (le - ls + 1) + len(new_lines)

        return ToolResult(
            True,
            f"Edited {params['path']}\n\n"
            f"--- REVISION CONTEXT ---\n{revision_context}\n"
            f"--- END CONTEXT ---\n"
            f"Lines: {total_lines} -> {new_total}  |  Content hash: {content_hash}  |  Verify line numbers if they look wrong",
            summary=f"Applied edit to: {params['path']}"
        )

    def _build_revision_context(
        self,
        original_lines: List[str],
        new_lines: List[str],
        ls: int,
        le: int,
        total_lines: int,
        replacement_content: str,
    ) -> str:
        """Build a revision context for the LLM.

        Shows the NEW file content with updated line numbers around the
        edit point, so the LLM can update its mental map for subsequent
        edits.

        Format:
          NNN| <line content>     (unchanged context line)
          NNN| <new line content> (replacement line)

        Lines are shown in their NEW positions after the edit.
        """
        context_lines = 3
        parts: List[str] = []

        # --- Lines above the edit (unchanged) ---
        above_start = max(1, ls - context_lines)
        above_end = ls - 1  # last line before the edit

        if above_end >= above_start:
            for i in range(above_start - 1, above_end):
                parts.append(f"  {i+1:4d}| {original_lines[i]}")

        # --- The new replacement content with updated line numbers ---
        new_start_line = ls
        for idx, line in enumerate(new_lines):
            parts.append(f"  {new_start_line + idx:4d}| {line}")

        # --- Lines below the edit (unchanged, after the replacement) ---
        # The first line after the replacement in the NEW file
        first_after_line_num = new_start_line + len(new_lines)
        below_start = first_after_line_num
        # total_lines is the ORIGINAL count; the new file may have more or fewer lines.
        # We need the actual new total to know how many lines exist below.
        new_total_lines = total_lines - (le - ls + 1) + len(new_lines)
        below_end = min(below_start + context_lines - 1, new_total_lines)

        if below_end >= below_start:
            # Map back to original-line indices for the lines that follow the edit
            below_orig_start = le  # 0-indexed: first line after the replaced range
            below_orig_end = min(below_orig_start + (below_end - below_start + 1), total_lines)
            for i in range(below_orig_start, below_orig_end):
                # Compute the NEW line number (original + shift from replacement)
                new_line_num = ls + len(new_lines) + (i - le)
                parts.append(f"  {new_line_num:4d}| {original_lines[i]}")

        return "\n".join(parts)
