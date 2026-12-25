"""write_file tool."""
import os
from typing import Any, Dict
from agent_engine.tools.base import BaseTool, ToolResult
from agent_engine.security import ensure_under_root


class WriteFileTool(BaseTool):
    name = "write_file"
    description = (
        "Write or overwrite a file with new content. "
        "Creates parent directories if needed. "
        "Use this to create new files or replace entire files. "
        "For targeted edits, use edit_file instead."
    )
    parameters = {"path": "string", "content": "string"}

    def execute(self, params: Dict[str, str]) -> ToolResult:
        path = ensure_under_root(params["path"], self.root_dir)
        content = params["content"]

        # Safety check: warn if overwriting an existing file with suspiciously small content
        if os.path.isfile(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    existing = f.read()
                existing_lines = existing.count('\n') + 1
                new_lines = content.count('\n') + 1 if content else 0
                if new_lines < existing_lines * 0.3 and new_lines < 50:
                    # Content is <30% of existing and <50 lines — likely incomplete
                    return ToolResult(
                        False, "",
                        error=(
                            f"Refused to overwrite {params['path']}: existing file has {existing_lines} lines "
                            f"but provided content has only {new_lines} lines. "
                            f"Use edit_file for targeted changes, or read the full file first before write_file."
                        )
                    )
            except OSError:
                pass  # Can't read existing file; proceed anyway

        # Create parent directories
        dir_path = os.path.dirname(path)
        if dir_path:
            os.makedirs(dir_path, exist_ok=True)

        # Write atomically using a temp file + rename
        tmp_path = path + '.tmp_write'
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except OSError as e:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return ToolResult(False, "", error=f"Cannot write file: {e}")

        # Verify the file was actually written
        with open(path, 'r', encoding='utf-8') as f:
            written = f.read()
        if written != content:
            return ToolResult(False, "",
                              error="File verification failed: written content does not match requested content")
        return ToolResult(True, f"Written {len(content)} chars to {params['path']}",
                          summary=f"Created/overwrote: {params['path']}")
