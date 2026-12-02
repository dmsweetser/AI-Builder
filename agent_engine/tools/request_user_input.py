"""request_user_input tool."""
import os
from typing import Dict
from agent_engine.tools.base import BaseTool, ToolResult


class RequestUserInputTool(BaseTool):
    name = "request_user_input"
    description = (
        "OPTIONAL: Use this tool to PAUSE the agent and request input from the user.\n"
        "This will STOP the agent's execution and wait for the user to respond.\n"
        "The user can then provide input which will be stored in the in-memory state\n"
        "and the agent will resume.\n"
        "Use this when you need the user to provide information, make a decision, or confirm an action.\n"
        "This tool WILL PAUSE processing — the agent will wait until the user provides input.\n"
        "If you just need to display information to the user without pausing, use respond_to_user instead.\n"
        "\n"
        "Parameters:\n"
        "  question: The question or prompt to show the user. Be specific and clear.\n"
    )
    parameters = {"question": "string"}

    def execute(self, params: Dict[str, str]) -> ToolResult:
        question = params["question"]
        # Store the question in the in-memory repo so the engine loop can
        # detect it and the UI can show the pending question.
        try:
            from agent_engine import get_job_state_repo
            repo = get_job_state_repo()
            repo.set_pending_user_input(self.job_id, question)
        except Exception:
            pass
        return ToolResult(
            True,
            question,
            summary=f"Requested user input ({len(question)} chars)",
        )
