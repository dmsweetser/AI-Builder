"""Task completed tool - signals task completion with a summary."""

import json
from typing import Any, Dict, List, Optional
from agent_engine.tools.base import BaseTool, ToolResult


# Tools that count as "knowledge capture" — at least one must have been
# called before task_completed can succeed.
_KB_TOOLS = {"kb_write", "kb_update"}


def _find_kb_calls(step_history: List[Dict[str, Any]]) -> List[str]:
    """Return the list of KB tool names that were called, if any."""
    found: List[str] = []
    for entry in step_history:
        tool_name = entry.get("tool", "")
        if tool_name in _KB_TOOLS and tool_name not in found:
            found.append(tool_name)
    return found


class TaskCompletedTool(BaseTool):
    """Signals that the task is complete and provides a summary.

    GATE: If kb_write or kb_update tools are available in the system, at
    least one must have been called before task_completed will succeed.
    This ensures knowledge is captured before the agent declares done.
    """

    name = "task_completed"
    description = (
        "Signals that the task is complete. Provide a summary of all changes made. "
        "NOTE: If kb_write or kb_update tools are available, you MUST call at least "
        "one of them before using task_completed."
    )
    parameters = {"summary": "string"}

    def execute(self, params: Dict[str, Any]) -> ToolResult:
        summary = params.get("summary", "Task completed.")

        # Check the job state repo for prior KB tool calls.
        kb_calls = self._check_kb_usage()

        if kb_calls is not None and not kb_calls:
            # KB tools exist but were never called — gate the completion.
            return ToolResult(
                success=False,
                content=json.dumps({
                    "task_completed": False,
                    "blocked": True,
                    "reason": (
                        "kb_write or kb_update must be called before task_completed "
                        "to capture knowledge from this run."
                    ),
                }),
                summary=(
                    "task_completed blocked: kb_write or kb_update was not called. "
                    "Please use one of those tools to save your findings before completing."
                ),
                error=(
                    "Knowledge capture required: you must call kb_write or kb_update "
                    "at least once before task_completed. Save key findings, patterns, "
                    "or lessons learned to the knowledge base, then call task_completed again."
                ),
            )

        return ToolResult(
            success=True,
            content=json.dumps({"task_completed": True, "summary": summary}),
            summary=f"Task completed: {summary}",
        )

    def _check_kb_usage(self) -> Optional[bool]:
        """Check if KB tools were called during this job.

        Returns:
            True  — at least one KB tool was called
            False — KB tools are available but none were called
            None  — KB tools are not available (no repo entry for this job)
        """
        if not self.job_id:
            return None

        try:
            from agent_engine import get_job_state_repo
            repo = get_job_state_repo()
            raw = repo.get_raw(self.job_id)
            if raw is None:
                # No repo entry — can't determine if KB tools exist
                return None
            step_history = getattr(raw, "step_history", [])
            found = _find_kb_calls(step_history)
            if found:
                return True
            # Repo entry exists (KB tools are available) but no KB calls made.
            return False
        except Exception:
            # If we can't reach the repo, don't block — let it through.
            return None
