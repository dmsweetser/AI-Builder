"""read_full_file tool - read file contents with line numbers, no truncation."""
import os
from typing import Dict

from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine.security import ensure_under_root


def _format_lines_with_numbers(content: str) -> str:
    """Format content with line numbers: ' 1 | line content'."""
    lines = content.splitlines(True)  # keep line endings
    if not lines:
        return ""

    total = len(lines)
    width = len(str(total))
    result = []
    for i, line in enumerate(lines, 1):
        result.append(f"{i:>{width}} | {line}")
    return ''.join(result)


class ReadFullFileTool(BaseTool):
    name = "read_full_file"
    description = (
        "Read the full contents of a file with line numbers, NO truncation. "
        "Returns the ENTIRE file content. "
        "Use this when the file is under ~20000 characters and you need the complete content "
        "to make correct editing or analysis decisions. This is more efficient than read_file "
        "(which may truncate at 10000 chars) for small-to-medium files. "
        "For files over ~20000 characters, use read_file or read_file with a line_range parameter instead."
    )
    parameters = {"path": "string"}

    def execute(self, params: Dict[str, str]) -> ToolResult:
        path = ensure_under_root(params["path"], self.root_dir)

        if not os.path.isfile(path):
            return ToolResult(False, "", error=f"File not found: {params['path']}")

        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read()
        except (OSError, PermissionError) as e:
            return ToolResult(False, "", error=f"Cannot read file: {e}")

        numbered = _format_lines_with_numbers(content)
        return ToolResult(True, numbered,
                          summary=f"{len(content)} chars, {len(content.splitlines())} lines ({os.path.getsize(path)} bytes)")
