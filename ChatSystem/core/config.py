#!/usr/bin/env python3
"""
Configuration management using Pydantic Settings
Loads from .env and provides validated settings
"""

import yaml
from pathlib import Path
from typing import Dict, Any, List, Optional
from pydantic import Field, field_validator, PrivateAttr
from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache

# Where the shipped config.yaml and the user's .env live. ChatSystem is meant to be
# started from other directories (tools are confined to the one it starts in).
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Single source of truth for accepted model ids (chat default + per-agent overrides).
VALID_MODELS = (
    "gpt-4o", "gpt-4o-mini", "gpt-4.1",
    "gpt-4.1-mini", "gpt-4.1-nano",
    "o3-mini", "o3", "gpt-5",
)


class Settings(BaseSettings):
    """
    Manages application settings using Pydantic for validation.

    Loads configuration from environment variables, a .env file, and a specified
    YAML file. Provides a centralized and validated source for all configuration
    parameters.

    Attributes:
        openai_api_key (str): The API key for OpenAI services.
        model_name (str): The default GPT model to be used for chat.
        max_tokens (int): The maximum number of tokens for a chat completion.
        temperature (float): The sampling temperature for generating responses.
        stream_responses (bool): Whether to stream chat responses.
        enable_tools (bool): Flag to enable or disable function calling tools.
        parallel_tool_calls (bool): Flag to enable parallel tool execution.
        max_agent_iterations (int): The maximum iterations for agentic workflows.
        enable_planning (bool): Flag to enable planning in agents.
        log_level (str): The logging level for the application.
        log_file (str): The file path for logging output.
        config_yaml_path (str): The path to the YAML configuration file.
    """

    # OpenAI Configuration
    openai_api_key: str = Field(..., description="OpenAI API key")

    # Model Selection
    model_name: str = Field(default="gpt-4o", description="Default model to use")

    # Chat Settings
    max_tokens: int = Field(default=4096, ge=1, le=128000)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    stream_responses: bool = Field(default=True)

    # Tool Settings
    enable_tools: bool = Field(default=True)
    parallel_tool_calls: bool = Field(default=False)
    tool_timeout_seconds: int = Field(default=60, ge=1, le=3600, description="Per-tool subprocess timeout")

    # Conversation / engine knobs
    max_tool_call_depth: int = Field(default=5, ge=1, le=20, description="Max recursive tool-call depth")
    history_file: Optional[str] = Field(default=None, description="Override path for conversation history JSON")

    # Agent Settings
    max_agent_iterations: int = Field(default=5, ge=1, le=20)
    enable_planning: bool = Field(default=True)

    # Logging
    log_level: str = Field(default="INFO")
    log_file: str = Field(default="chatsystem.log")

    # Config file path
    config_yaml_path: str = Field(default="config.yaml")

    _yaml_cache: Optional[Dict[str, Any]] = PrivateAttr(default=None)

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", ".env"),  # the later file wins
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore"
    )

    @field_validator("model_name")
    @classmethod
    def validate_model(cls, v: str) -> str:
        """
        Validates the provided model name against a list of known models.

        Args:
            v (str): The model name to validate.

        Returns:
            str: The validated model name.

        Raises:
            ValueError: If the model name is not in the list of valid models.
        """
        if v not in VALID_MODELS:
            raise ValueError(f"Model must be one of: {', '.join(VALID_MODELS)}")
        return v

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """
        Validates the provided log level against a list of valid levels.

        Args:
            v (str): The log level to validate.

        Returns:
            str: The validated log level in uppercase.

        Raises:
            ValueError: If the log level is not in the list of valid levels.
        """
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        v_upper = v.upper()
        if v_upper not in valid_levels:
            raise ValueError(f"Log level must be one of: {', '.join(valid_levels)}")
        return v_upper

    def load_yaml_config(self) -> Dict[str, Any]:
        """
        Loads additional configuration from a YAML file.

        The path to the YAML file is specified by the `config_yaml_path`
        attribute. Unless that was set explicitly, a working directory without a
        config.yaml falls back to the project's own. If the file does not exist,
        an empty dictionary is returned.

        Returns:
            Dict[str, Any]: A dictionary containing the YAML configuration, or
            an empty dictionary if the file doesn't exist.
        """
        if self._yaml_cache is not None:
            return self._yaml_cache

        yaml_path = Path(self.config_yaml_path)
        if not yaml_path.exists() and "config_yaml_path" not in self.model_fields_set:
            yaml_path = PROJECT_ROOT / yaml_path
        if yaml_path.exists():
            with open(yaml_path, 'r') as f:
                # Cache the parsed YAML content to avoid redundant disk I/O and parsing
                self._yaml_cache = yaml.safe_load(f) or {}
        else:
            self._yaml_cache = {}

        return self._yaml_cache

    def _yaml_section(self, *path: str) -> Dict[str, Any]:
        """
        Returns a (nested) section of the YAML config, e.g. ("agents", "task_executor").

        A missing section, or one whose entries are all commented out (null in
        YAML), is empty.

        Raises:
            ValueError: If something other than a mapping is found on the way.
        """
        section: Any = self.load_yaml_config()
        for depth in range(len(path) + 1):
            if section is None:
                return {}
            if not isinstance(section, dict):
                name = ".".join(path[:depth]) or "the file"
                raise ValueError(
                    f"{self.config_yaml_path}: {name} must contain 'name: value' settings, "
                    f"got {section!r}"
                )
            if depth < len(path):
                section = section.get(path[depth])
        return section

    def _yaml_value(
        self,
        section: Dict[str, Any],
        name: str,
        default: Any,
        minimum: float = 0,
        maximum: Optional[float] = None,
    ) -> Any:
        """
        Reads one setting, checked against the type of its default.

        Args:
            section (Dict[str, Any]): The section holding the setting.
            name (str): The setting's dotted name; the last part is its key.
            default (Any): A bool, int, float or string, used if the setting is
                absent, null or blank.
            minimum (float, optional): The smallest number accepted.
            maximum (Optional[float], optional): The largest number accepted.

        Raises:
            ValueError: If the value has the wrong type or is out of range.
        """
        value = section.get(name.rpartition(".")[2])
        if value is None:
            return default
        if isinstance(default, bool):
            valid, expected = isinstance(value, bool), "true or false"
        elif isinstance(default, str):
            valid, expected = isinstance(value, str), "a name"
            if valid and not value.strip():
                return default
        else:
            types = int if isinstance(default, int) else (int, float)
            valid = (
                isinstance(value, types) and not isinstance(value, bool)
                and value >= minimum and (maximum is None or value <= maximum)
            )
            expected = "a whole number" if isinstance(default, int) else "a number"
            expected += (
                f" of at least {minimum}" if maximum is None
                else f" between {minimum} and {maximum}"
            )
        if not valid:
            raise ValueError(f"{self.config_yaml_path}: {name} must be {expected}, got {value!r}")
        return value

    def get_model_for_task(self, task_type: str = "general") -> str:
        """
        Retrieves the optimal model name for a given task type from the YAML config.

        This allows for specialized models to be used for different tasks (e.g.,
        'reasoning', 'coding'). If a model for the specified task type is not
        found, the default model name is returned.

        Args:
            task_type (str, optional): The type of task. Defaults to "general".

        Returns:
            str: The recommended model name for the task.
        """
        # Map task type to model
        models = self._yaml_section("models")
        return self._yaml_value(models, f"models.{task_type}", self.model_name)

    def get_enabled_tools(self) -> List[str]:
        """
        Gets the list of enabled tool names from the YAML configuration.

        If the `enable_tools` setting is `False`, this returns an empty list.
        Otherwise, it reads the list of enabled tools from the 'tools' section
        of the YAML config. Without an `enabled` key every tool is enabled; with
        the key but nothing under it (all entries commented out), none is.

        Returns:
            List[str]: A list of names of the enabled tools.

        Raises:
            ValueError: If `tools.enabled` is not a list of names.
        """
        if not self.enable_tools:
            return []

        tools_config = self._yaml_section("tools")
        if "enabled" not in tools_config:
            from ..tools.tool_adapter import ToolAdapter
            return list(ToolAdapter.TOOL_DEFINITIONS)

        # Never return None: ToolRegistry takes that to mean "all tools"
        enabled = tools_config["enabled"]
        if enabled is None:
            return []
        if not isinstance(enabled, list) or not all(
            isinstance(name, str) or name is None for name in enabled
        ):
            raise ValueError(
                f"{self.config_yaml_path}: tools.enabled must be a list of tool names, "
                f"got {enabled!r}"
            )
        return [name for name in enabled if name is not None]

    def get_agent_config(self) -> Dict[str, Any]:
        """
        Retrieves the agent configuration from the YAML file.

        This method fetches the 'agent' section from the YAML configuration,
        providing default values for key agent parameters if they are not
        specified.

        Returns:
            Dict[str, Any]: A dictionary containing the agent configuration.
        """
        agent = self._yaml_section("agent")

        return {
            "max_iterations": self._yaml_value(
                agent, "agent.max_iterations", self.max_agent_iterations, minimum=1),
            "enable_planning": self._yaml_value(
                agent, "agent.enable_planning", self.enable_planning),
            "default_agent": self._yaml_value(agent, "agent.default_agent", "task_executor"),
        }

    def get_agent_config_for(self, agent_name: str) -> Dict[str, Any]:
        """
        Returns the resolved per-agent configuration, merging the agent-specific
        `agents.<name>` YAML block over the general `agent` defaults.

        Args:
            agent_name (str): The config key for the agent (e.g. "task_executor").

        Returns:
            Dict[str, Any]: Resolved per-agent settings (model may be None,
            meaning "let the agent pick its own task tier / default model").
        """
        base = self.get_agent_config()
        agent = self._yaml_section("agents", agent_name)
        model = self._yaml_value(agent, f"agents.{agent_name}.model", "") or None
        if model is not None and model not in VALID_MODELS:
            raise ValueError(
                f"{self.config_yaml_path}: agents.{agent_name}.model '{model}' is not a supported model: "
                f"{', '.join(VALID_MODELS)}"
            )
        return {
            "max_iterations": self._yaml_value(
                agent, f"agents.{agent_name}.max_iterations", base["max_iterations"], minimum=1),
            "enable_planning": self._yaml_value(
                agent, f"agents.{agent_name}.enable_planning", base["enable_planning"]),
            "model": model,
        }

    def get_conversation_config(self) -> Dict[str, Any]:
        """
        Returns the `conversation` YAML block with defaults.

        Returns:
            Dict[str, Any]: Conversation persistence and summarization settings.
        """
        conv = self._yaml_section("conversation")

        def value(key: str, default: Any, **limits: float) -> Any:
            return self._yaml_value(conv, f"conversation.{key}", default, **limits)

        return {
            "auto_save_history": value("auto_save_history", True),
            "auto_summarize_enabled": value("auto_summarize_enabled", True),
            "summarize_threshold": value("summarize_threshold", 0.85, maximum=1),
            "summarize_target_ratio": value("summarize_target_ratio", 0.6, maximum=1),
            "max_tokens_default": value("max_tokens_default", 128000, minimum=1),
        }

    def get_cli_config(self) -> Dict[str, Any]:
        """
        Returns the `cli` YAML block with defaults.

        Returns:
            Dict[str, Any]: CLI presentation settings.
        """
        cli = self._yaml_section("cli")
        return {
            "theme": self._yaml_value(cli, "cli.theme", "monokai"),
            "show_timestamps": self._yaml_value(cli, "cli.show_timestamps", True),
            "show_token_usage": self._yaml_value(cli, "cli.show_token_usage", True),
            "auto_save_history": self._yaml_value(cli, "cli.auto_save_history", True),
        }


@lru_cache()
def get_settings() -> Settings:
    """
    Retrieves a cached instance of the Settings object.

    This function uses an LRU (Least Recently Used) cache to ensure that the
    Settings object is instantiated only once, providing a singleton-like
    behavior for accessing application settings.

    Returns:
        Settings: The cached instance of the application settings.
    """
    # openai_api_key is populated from the environment / .env by pydantic-settings.
    return Settings()  # type: ignore[call-arg]


# Model pricing information (per 1M tokens)
MODEL_PRICING = {
    "gpt-4o": {"input": 2.50, "output": 10.00},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4.1": {"input": 2.00, "output": 8.00},  # Estimated 26% cheaper
    "gpt-4.1-mini": {"input": 0.12, "output": 0.48},
    "gpt-4.1-nano": {"input": 0.08, "output": 0.32},
    "o3-mini": {"input": 1.00, "output": 4.00},
    "o3": {"input": 10.00, "output": 40.00},
    "gpt-5": {"input": 15.00, "output": 60.00},  # Estimated
}


def calculate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """
    Calculates the estimated cost of an OpenAI API call based on token usage.

    This function uses a predefined pricing model for various GPT models to
    calculate the cost. If the specified model is not found in the pricing
    map, it defaults to 'gpt-4o' pricing.

    Args:
        model (str): The name of the model used for the API call.
        input_tokens (int): The number of tokens in the input prompt.
        output_tokens (int): The number of tokens in the generated response.

    Returns:
        float: The total calculated cost for the API call.
    """
    pricing = MODEL_PRICING.get(model, MODEL_PRICING["gpt-4o"])

    input_cost = (input_tokens / 1_000_000) * pricing["input"]
    output_cost = (output_tokens / 1_000_000) * pricing["output"]

    return input_cost + output_cost
