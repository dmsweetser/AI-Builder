"""read_file_range tool - read a specific range of lines from a file with line numbers."""
import os
from typing import Dict

from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine.security import ensure_under_root


def _format_lines_with_numbers(content: str, start_line: int = 1) -> str:
    """Format content with line numbers: ' 50 | line content' (starts at start_line)."""
    lines = content.splitlines(True)  # keep line endings
    if not lines:
        return ""

    total = start_line + len(lines) - 1
    width = len(str(total))
    result = []
    for i, line in enumerate(lines, start_line):
        result.append(f"{i:>{width}} | {line}")
    return ''.join(result)


class ReadFileRangeTool(BaseTool):
    name = "read_file_range"
    description = (
        "Read a specific range of lines from a file with line numbers. "
        "Use this for large files to avoid reading everything. "
        "The response summary includes the total line count of the file, "
        "so you always know the file's full size. "
        "line_range format: 'start-end' (1-indexed, inclusive). "
        "Example: '1-50' reads lines 1 through 50. "
    )
    parameters = {"path": "string", "line_range": "string"}

    def execute(self, params: Dict[str, str]) -> ToolResult:
        path = ensure_under_root(params["path"], self.root_dir)

        # Accept 'lines' as an alias for 'line_range'
        line_range = params.get("line_range", params.get("lines", ""))

        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                all_lines = f.readlines()
        except (OSError, PermissionError) as e:
            return ToolResult(False, "", error=f"Cannot read file: {e}")

        try:
            start_str, end_str = line_range.split("-", 1)
            start = int(start_str.strip()) - 1
            end = int(end_str.strip())
        except (ValueError, IndexError):
            return ToolResult(False, "", error=f"Invalid line_range format: '{line_range}'. Use 'start-end' (1-indexed, inclusive).")

        # Validate bounds
        if start < 0:
            start = 0
        if end > len(all_lines):
            end = len(all_lines)
        if start >= len(all_lines):
            return ToolResult(False, "", error=f"Start line {start + 1} is beyond the file's {len(all_lines)} lines. Read fewer lines or use a smaller range.")
        if start >= end:
            return ToolResult(False, "", error=f"Invalid range: start ({start + 1}) >= end ({end}). The file has {len(all_lines)} lines total. Use a valid range like '1-50'.")
        if start == 0 and end == len(all_lines):
            return ToolResult(False, "", error=f"Requested all {len(all_lines)} lines. For small files (<20000 chars), use read_full_file instead. For large files, use a smaller range.")

        content = ''.join(all_lines[start:end])
        numbered = _format_lines_with_numbers(content, start_line=start + 1)
        return ToolResult(True, numbered,
                          summary=f"Lines {start + 1}-{end} of {len(all_lines)} lines ({os.path.getsize(path)} bytes)")
