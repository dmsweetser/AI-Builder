"""Task completed tool - signals task completion with a summary."""

import json
from typing import Any, Dict, List, Optional
from agent_engine.tools.base import BaseTool, ToolResult


# Tools that count as "knowledge capture".
# task_completed requires BOTH:
#   1. kb_update_map  (the mental map must be updated)
#   2. kb_write OR kb_update  (at least one knowledge entry must exist)
_KB_UPDATE_MAP = {"kb_update_map"}
_KB_WRITE_OR_UPDATE = {"kb_write", "kb_update"}


def _find_kb_calls(step_history: List[Dict[str, Any]]) -> dict:
    """Return a dict with sets of KB tool names that were called, if any.

    Only SUCCESSFUL calls count: a failed kb_update_map (bad params,
    interrupted, etc.) must not unlock task_completed, or knowledge
    capture can be skipped by emitting a broken call and completing.
    Entries without a result dict (e.g. llm_call rows) never count.
    """
    has_update_map = False
    has_write_or_update = False
    for entry in step_history:
        tool_name = entry.get("tool", "")
        if tool_name not in _KB_UPDATE_MAP and tool_name not in _KB_WRITE_OR_UPDATE:
            continue
        result = entry.get("result")
        if isinstance(result, dict) and not result.get("success", False):
            continue
        if tool_name in _KB_UPDATE_MAP:
            has_update_map = True
        if tool_name in _KB_WRITE_OR_UPDATE:
            has_write_or_update = True
    return {"has_update_map": has_update_map, "has_write_or_update": has_write_or_update}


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

        if kb_calls is not None and not kb_calls["has_update_map"]:
            # kb_update_map was never called — gate the completion.
            return ToolResult(
                success=False,
                content=json.dumps({
                    "task_completed": False,
                    "blocked": True,
                    "reason": (
                        "kb_update_map must be called before task_completed "
                        "to capture the knowledge map for this run."
                    ),
                }),
                summary=(
                    "task_completed blocked: kb_update_map was not called. "
                    "Please call kb_update_map before completing."
                ),
                error=(
                    "Knowledge capture required: you must call kb_update_map "
                    "before task_completed. Save key findings, patterns, "
                    "or lessons learned to the knowledge base, then call task_completed again."
                ),
            )

        if kb_calls is not None and not kb_calls["has_write_or_update"]:
            # kb_write or kb_update was never called — gate the completion.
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

    def _check_kb_usage(self) -> Optional[dict]:
        """Check if KB tools were called during this job.

        Returns:
            dict with {"has_update_map": bool, "has_write_or_update": bool}
                when KB tools are available in the system.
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
            return found
        except Exception:
            # If we can't reach the repo, don't block — let it through.
            return None
