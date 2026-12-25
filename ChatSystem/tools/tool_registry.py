#!/usr/bin/env python3
"""
ToolRegistry - Register and manage available tools
"""

import warnings
from typing import List, Dict, Any, Optional, Callable

from .tool_adapter import ToolAdapter
from .tool_executor import ToolExecutor
from .tool_result import ToolExecutionResult, ToolStatus


class ToolRegistry:
    """
    Manages the registration and execution of tools available to the ChatSystem.

    This class acts as a central point for accessing tool definitions and
    executing them. It uses a `ToolAdapter` to get the OpenAI-compatible
    schemas and a `ToolExecutor` to run the tools.

    Attributes:
        utils_dir (Optional[str]): The directory where the utility tools are located.
        executor (ToolExecutor): An instance of the tool executor.
        adapter (ToolAdapter): An instance of the tool adapter.
        enabled_tools (List[str]): A list of the names of the enabled tools.
        tools (List[Dict[str, Any]]): A list of the OpenAI-formatted
            definitions for the enabled tools.
    """

    def __init__(
        self,
        utils_dir: Optional[str] = None,
        enabled_tools: Optional[List[str]] = None,
        timeout: int = 60,
        sandbox_root: Optional[str] = None,
        allowed_url_hosts: Optional[List[str]] = None,
    ):
        """
        Initializes the ToolRegistry.

        Args:
            utils_dir (Optional[str], optional): The directory containing the
                utility tools. Defaults to None.
            enabled_tools (Optional[List[str]], optional): A list of tool names
                to enable; other tools are neither offered nor executed, and
                unknown names are warned about. If None, all tools are enabled.
                Defaults to None.
            timeout (int, optional): Per-tool subprocess timeout in seconds.
            sandbox_root (Optional[str], optional): Restrict path args to this root.
            allowed_url_hosts (Optional[List[str]], optional): SSRF allow-list.
        """
        self.utils_dir = utils_dir
        self.executor = ToolExecutor(
            utils_dir,
            timeout=timeout,
            sandbox_root=sandbox_root,
            allowed_url_hosts=allowed_url_hosts,
        )
        self.adapter = ToolAdapter()

        # Get enabled tools
        if enabled_tools is None:
            # Enable all tools by default
            self.enabled_tools = list(self.adapter.TOOL_DEFINITIONS.keys())
        else:
            self.enabled_tools = enabled_tools
            unknown = [name for name in enabled_tools if name not in self.adapter.TOOL_DEFINITIONS]
            if unknown:
                warnings.warn(
                    f"Ignoring unknown tool name(s) in tools.enabled: {', '.join(map(str, unknown))}. "
                    f"Known tools: {', '.join(self.adapter.TOOL_DEFINITIONS)}",
                    stacklevel=2,
                )

        # Get tool schemas
        self.tools = self.adapter.get_enabled_tools(self.enabled_tools)

    def get_tools(self) -> List[Dict[str, Any]]:
        """
        Gets the OpenAI-formatted definitions for all enabled tools.

        Returns:
            List[Dict[str, Any]]: A list of tool definitions.
        """
        return self.tools

    def execute_tool(self, function_name: str, arguments: Dict[str, Any]) -> ToolExecutionResult:
        """
        Executes an enabled tool by its function name with the given arguments.

        Args:
            function_name (str): The name of the function to execute.
            arguments (Dict[str, Any]): The arguments for the function.

        Returns:
            ToolExecutionResult: The structured result of the tool's execution.
        """
        if (
            function_name in self.executor.function_to_util
            and function_name not in self.list_available_tools()
        ):
            return ToolExecutionResult(
                status=ToolStatus.ERROR,
                tool_name=function_name,
                duration=0.0,
                error_message=f"Tool {function_name} is disabled (see tools.enabled in config.yaml)",
                error_type="ToolDisabledError",
            )
        return self.executor.execute(function_name, arguments)

    def get_tool_executor(self) -> Callable:
        """
        Returns the executor function.

        This method provides a direct reference to `execute_tool`, which can be
        passed to the `ChatEngine` for handling tool calls.

        Returns:
            Callable: The tool execution function.
        """
        return self.execute_tool

    def list_available_tools(self) -> List[str]:
        """
        Lists the names of all enabled tools.

        Returns:
            List[str]: A list of the function names of the enabled tools.
        """
        return [tool["function"]["name"] for tool in self.tools]

    def get_tool_description(self, function_name: str) -> Optional[str]:
        """
        Gets the description of a specific tool.

        Args:
            function_name (str): The name of the tool's function.

        Returns:
            Optional[str]: The description of the tool, or None if the tool
            is not found.
        """
        for tool in self.tools:
            if tool["function"]["name"] == function_name:
                return tool["function"]["description"]
        return None
