"""Runtime configuration for the agentic engine."""
import os
import sys
import json
import logging
from typing import Optional

# Global settings cache set by app.py
_global_settings = {}


def set_global_settings(settings: dict):
    """Set the global settings dict for engine config access."""
    global _global_settings
    _global_settings = settings


def get_global_settings() -> dict:
    """Get the global settings dict."""
    return _global_settings


def _settings_get(key: str, default=None):
    """Get a value from global settings.

    Checks in order:
    1. Global settings dict (lowercase key)
    2. Provided default

    No os.environ fallback — settings are loaded from settings.json
    by app.py and pushed into the global settings dict, keeping
    multiple app instances independent.
    """
    val = _global_settings.get(key)
    if val is not None:
        return val
    return default


class EngineConfig:
    """Runtime configuration for the agentic engine."""

    @staticmethod
    def get_root_directory() -> str:
        val = _settings_get("root_directory")
        return val if val else os.getcwd()

    @staticmethod
    def get_log_file_path(root_dir: str = "") -> str:
        from agent_engine._paths import get_exe_dir
        return os.path.join(get_exe_dir(), "aib_instance", "output", "utility.log")

    @staticmethod
    def get_custom_endpoint_url() -> Optional[str]:
        return _settings_get("custom_endpoint_url")

    @staticmethod
    def get_custom_api_key() -> Optional[str]:
        return _settings_get("custom_api_key")

    @staticmethod
    def get_custom_model_name() -> Optional[str]:
        return _settings_get("custom_model_name")

    @staticmethod
    def get_custom_verify_ssl() -> bool:
        val = _settings_get("custom_verify_ssl", False)
        if isinstance(val, bool):
            return val
        return str(val).lower() == "true"

    @staticmethod
    def get_timeout() -> int:
        val = _settings_get("timeout", 300)
        return int(val)

    @staticmethod
    def get_max_steps() -> int:
        val = _settings_get("max_steps", 500)
        return int(val)

    @staticmethod
    def get_jd_cli_path() -> Optional[str]:
        return _settings_get("jd_cli_path")

    @staticmethod
    def get_java_home() -> Optional[str]:
        return _settings_get("java_home")

    @staticmethod
    def get_dotnet_cli_path() -> Optional[str]:
        return _settings_get("dotnet_cli_path")

    @staticmethod
    def get_shared_tools_dir() -> Optional[str]:
        return _settings_get("shared_tools_dir")

    @staticmethod
    def get_enabled_tools() -> Optional[list]:
        tools_str = _settings_get("AIB_ENABLED_TOOLS")
        if tools_str:
            try:
                return json.loads(tools_str)
            except Exception:
                return None
        return None

    @staticmethod
    def get_max_tool_result_length() -> int:
        val = _settings_get("max_tool_result_length", 10000)
        return int(val)

    @staticmethod
    def get_max_context_tokens() -> int:
        """Get the model's total context window in tokens.

        This is the *window*, not the prompt budget: the engine
        subtracts the reply reserve (max_tokens=8192) and a safety
        margin via ``context_manager.prompt_budget`` before trimming.
        Returns 0 for unlimited/unknown, which disables trimming.

        Precedence: settings value, then ``AIB_MAX_CONTEXT_TOKENS``
        env var, then a conservative 32768 default (typical local
        llama.cpp ``-c``) so trimming engages on long runs instead of
        the conversation growing until the server rejects the prompt.
        """
        val = _settings_get("max_context_tokens")
        if val is None:
            env_val = os.environ.get("AIB_MAX_CONTEXT_TOKENS")
            if env_val:
                try:
                    return int(env_val)
                except ValueError:
                    pass
            return 32768  # default window — trimming engages on long runs
        return int(val)

    @staticmethod
    def get_context_output_reserve() -> int:
        """Tokens reserved for the model's reply (must match the
        ``max_tokens`` sent to the endpoint)."""
        val = _settings_get("context_output_reserve")
        if val is None:
            return 8192
        return int(val)

    @staticmethod
    def get_live_instruction(job_id: str, base_dir: Optional[str] = None) -> Optional[str]:
        """Read a pending live instruction from the JobStateRepository.

        The instruction is consumed (removed from the repo) after reading,
        making this idempotent.
        """
        from agent_engine import get_job_state_repo
        repo = get_job_state_repo()
        inst = repo.consume_pending_live_instruction(job_id)
        return inst

    @staticmethod
    def get_resume_input(job_id: str, base_dir: Optional[str] = None) -> Optional[str]:
        """Read a pending resume input from the JobStateRepository.

        The answer is consumed (removed from the repo) after reading,
        making this idempotent.
        """
        from agent_engine import get_job_state_repo
        repo = get_job_state_repo()
        answer = repo.consume_pending_user_input(job_id)
        return answer
