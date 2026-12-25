#!/usr/bin/env python3
"""
ChatEngine - OpenAI GPT integration with streaming and function calling
"""

import json
import concurrent.futures
from typing import Optional, Dict, Any, List, Iterator, Callable, cast
from openai import OpenAI
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)

from .config import Settings, calculate_cost
from .conversation import ConversationManager, Message
from .tool_metrics import ToolMetrics
from ..tools.tool_result import ToolExecutionResult


class ChatEngine:
    # Bolt: Shared client cache to avoid redundant OpenAI client initialization overhead (~33ms)
    _client_cache: Dict[str, OpenAI] = {}

    # Reasoning-style models (o-series and gpt-5) have different parameter
    # requirements: no `temperature`, and `max_completion_tokens` not `max_tokens`.
    # Prefixes cover GA + dated variants (o1, o1-mini, o3, o3-mini, o4-mini, ...).
    REASONING_MODELS = ("o1", "o3", "o4", "gpt-5")

    # The o-series rejects `parallel_tool_calls` outright (400 "Unsupported
    # parameter"), whatever its value. gpt-5 accepts it.
    NO_PARALLEL_TOOL_CALLS_PARAM = ("o1", "o3", "o4")

    """
    The main engine for handling chat interactions with OpenAI's GPT models.

    This class orchestrates the entire chat process, including managing the
    conversation history, making API calls to OpenAI, handling streaming
    responses, and coordinating function calling with registered tools.



    Attributes:
        settings (Settings): The application settings object.
        client (OpenAI): The OpenAI API client.
        conversation (ConversationManager): The manager for the conversation history.
        tools (List[Dict[str, Any]]): A list of tools available for function calling.
        tool_executor (Optional[Callable]): The function that executes tool calls.
        tool_call_depth (int): The current recursion depth for tool calls.
        max_tool_call_depth (int): The maximum allowed recursion depth for tool calls.
        stats (Dict[str, Any]): A dictionary for tracking usage statistics.
    """

    def __init__(
        self,
        settings: Optional[Settings] = None,
        conversation: Optional[ConversationManager] = None,
        history_file: Optional[str] = None,
    ):
        """
        Initializes the ChatEngine.

        Args:
            settings (Optional[Settings], optional): An instance of the Settings
                class. If None, default settings are loaded. Defaults to None.
            conversation (Optional[ConversationManager], optional): An instance
                of the ConversationManager. If None, a new one is created.
                Defaults to None.
            history_file (Optional[str], optional): History-file path for the
                default-built conversation (e.g. a named session's file).
                Overrides `settings.history_file`. Ignored when `conversation`
                is provided. Defaults to None.
        """
        from .config import get_settings

        self.settings = settings or get_settings()

        # Bolt: Reuse OpenAI client from cache if available for the same API key to save ~33ms
        api_key = self.settings.openai_api_key
        if api_key not in self._client_cache:
            self._client_cache[api_key] = OpenAI(api_key=api_key)
        self.client = self._client_cache[api_key]

        # Initialize conversation manager from the conversation config block.
        # NOTE: the context window is `max_tokens_default` (e.g. 128000), NOT the
        # completion cap `settings.max_tokens` (e.g. 4096) — those are different limits.
        if conversation:
            self.conversation = conversation
        else:
            conv_cfg = self.settings.get_conversation_config()
            self.conversation = ConversationManager(
                model=self.settings.model_name,
                max_tokens=conv_cfg["max_tokens_default"],
                auto_save=conv_cfg["auto_save_history"],
                history_file=history_file or self.settings.history_file,
                auto_summarize_enabled=conv_cfg["auto_summarize_enabled"],
                summarize_threshold=conv_cfg["summarize_threshold"],
                summarize_target_ratio=conv_cfg["summarize_target_ratio"],
            )

        # Tool registry (will be set by tool system)
        self.tools: List[Dict[str, Any]] = []
        self.tool_executor: Optional[Callable] = None
        
        # Tool call recursion tracking
        self.tool_call_depth = 0
        self.max_tool_call_depth = self.settings.max_tool_call_depth  # Prevent infinite recursion

        # Statistics
        self.stats = {
            "total_requests": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cost": 0.0,
            "tool_calls_made": 0,
        }

        # Tool telemetry - per-tool metrics
        self.tool_metrics: Dict[str, ToolMetrics] = {}

    def register_tools(self, tools: List[Dict[str, Any]], executor: Callable):
        """
        Registers a list of tools and an executor function for handling tool calls.

        Args:
            tools (List[Dict[str, Any]]): A list of tool definitions that
                conform to the OpenAI API's function calling schema.
            executor (Callable): A callable function that takes the tool name
                and arguments and executes the tool.
        """
        self.tools = tools
        self.tool_executor = executor

    def chat(
        self,
        message: str,
        model: Optional[str] = None,
        stream: Optional[bool] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> Iterator[str]:
        """
        Sends a message to the chat model and gets a response.

        This is the main entry point for interacting with the chat engine. It
        handles both streaming and non-streaming responses.

        Args:
            message (str): The user's message.
            model (Optional[str], optional): The model to use for this specific
                request. Defaults to the one in settings.
            stream (Optional[bool], optional): Whether to stream the response.
                Defaults to the value in settings.
            max_tokens (Optional[int], optional): The maximum tokens for the
                response. Defaults to the value in settings.
            temperature (Optional[float], optional): The sampling temperature.
                Defaults to the value in settings.

        Returns:
            Iterator[str]: An iterator that yields response chunks. If streaming
            is disabled, it yields a single chunk with the full response.
        """

        # Add user message to conversation
        user_message = self.conversation.add_message(role="user", content=message)

        # Use defaults from settings
        model = model or self.settings.model_name
        stream = stream if stream is not None else self.settings.stream_responses
        max_tokens = max_tokens or self.settings.max_tokens
        temperature = temperature if temperature is not None else self.settings.temperature

        # Check if streaming
        if stream:
            # Streaming response - return generator
            return self._chat_generator(model, max_tokens, temperature, user_message)
        else:
            # Non-streaming response - wrap in single-yield generator for API consistency
            return self._chat_single_response(model, max_tokens, temperature, user_message)

    def _settle_failed_turn(self, user_message: Message, partial_reply: str = "") -> None:
        """
        Leaves history usable after a turn was cut short by an error or Ctrl-C.

        A user message nothing answered is removed: kept, it would be resent with
        every later request (an oversized one would then fail all of them) and
        be duplicated by a retry. If part of the reply was already delivered,
        that part is recorded instead. Once a tool round has been recorded the
        user message is no longer last, and history is left alone.
        """
        messages = self.conversation.messages
        if not messages or messages[-1] is not user_message:
            return
        if partial_reply:
            self.conversation.add_message(role="assistant", content=partial_reply)
            return
        messages.pop()
        self.conversation._reset_state()
        if self.conversation.auto_save:
            self.conversation._save_history()

    def _chat_single_response(
        self, model: str, max_tokens: int, temperature: float, user_message: Message
    ) -> Iterator[str]:
        """
        Handles a non-streaming chat response.

        This method calls the OpenAI API for a single completion and yields the
        entire response in a single iteration, conforming to the iterator
        interface of the `chat` method.

        Args:
            model (str): The model to use.
            max_tokens (int): The maximum tokens for the response.
            temperature (float): The sampling temperature.
            user_message (Message): The message that opened this turn.

        Yields:
            Iterator[str]: An iterator containing the single, complete response.
        """
        try:
            response, tool_calls_handled = self._chat_completion(model, max_tokens, temperature)
        except BaseException:
            self._settle_failed_turn(user_message)
            raise

        # Add assistant response only if tools weren't used
        # Tool handling adds its own messages to the conversation
        if not tool_calls_handled and response:
            self.conversation.add_message(role="assistant", content=response)

        # Compress context if it has grown past the configured threshold
        self.conversation.maybe_auto_summarize()

        yield response

    def _chat_generator(
        self, model: str, max_tokens: int, temperature: float, user_message: Message
    ) -> Iterator[str]:
        """
        Handles a streaming chat response.

        This method makes a streaming API call to OpenAI and yields each chunk
        of the response as it is received.

        Args:
            model (str): The model to use.
            max_tokens (int): The maximum tokens for the response.
            temperature (float): The sampling temperature.
            user_message (Message): The message that opened this turn.

        Yields:
            Iterator[str]: An iterator that yields each chunk of the response.
        """
        full_response_parts = []
        had_tool_calls = False

        try:
            for chunk, is_tool_response in self._chat_stream(model, max_tokens, temperature):
                full_response_parts.append(chunk)
                had_tool_calls = is_tool_response
                yield chunk
        except BaseException:  # includes Ctrl-C and the caller closing the stream
            self._settle_failed_turn(user_message, "".join(full_response_parts))
            raise

        # Add assistant response only if tools weren't used
        # Tool handling adds its own messages to the conversation
        if not had_tool_calls and full_response_parts:
            full_response = "".join(full_response_parts)
            if full_response:
                self.conversation.add_message(role="assistant", content=full_response)

        # Compress context if it has grown past the configured threshold
        self.conversation.maybe_auto_summarize()

    def _build_params(self, model: str, max_tokens: int, temperature: float) -> Dict[str, Any]:
        """
        Builds the chat-completion request for the current conversation.

        Args:
            model (str): The model to use.
            max_tokens (int): The maximum tokens for the response.
            temperature (float): The sampling temperature.

        Returns:
            Dict[str, Any]: Keyword arguments for `chat.completions.create`.
        """
        params: Dict[str, Any] = {
            "model": model,
            "messages": self.conversation.get_messages(),
        }

        # Reasoning models don't support temperature, and use
        # max_completion_tokens instead of max_tokens
        if model.startswith(self.REASONING_MODELS):
            params["max_completion_tokens"] = max_tokens
        else:
            params["temperature"] = temperature
            params["max_tokens"] = max_tokens

        # Add tools if available and enabled
        if self.tools and self.settings.enable_tools:
            params["tools"] = self.tools
            if not model.startswith(self.NO_PARALLEL_TOOL_CALLS_PARAM):
                params["parallel_tool_calls"] = self.settings.parallel_tool_calls

        return params

    def _record_usage(self, model: str, usage: Any) -> None:
        """Adds one response's token usage and cost, if reported, to the statistics."""
        if not usage:
            return
        self.stats["total_input_tokens"] += usage.prompt_tokens
        self.stats["total_output_tokens"] += usage.completion_tokens
        self.stats["total_cost"] += calculate_cost(
            model, usage.prompt_tokens, usage.completion_tokens
        )

    @staticmethod
    def _ending_notice(finish_reason: Optional[str], has_text: bool, max_tokens: int) -> str:
        """
        Explains a reply that did not end normally; "" for one that did.

        Without it, a reasoning model that spends its whole budget thinking (or
        a filtered reply) reaches the user as a silent blank.
        """
        if finish_reason == "length" and has_text:
            notice = f"[Reply cut off at the {max_tokens}-token limit. Raise MAX_TOKENS for longer replies.]"
        elif finish_reason == "length":
            notice = f"[No reply: the model used all {max_tokens} tokens before answering. Raise MAX_TOKENS.]"
        elif finish_reason == "content_filter":
            notice = "[Reply stopped by the API's content filter.]"
        else:
            return ""
        return f"\n\n{notice}" if has_text else notice

    def _reply_text(self, choice: Any, max_tokens: int) -> str:
        """The text of a completed choice: its content or refusal, plus any ending notice."""
        text = choice.message.content or ""
        refusal = getattr(choice.message, "refusal", None)
        if not text and isinstance(refusal, str):
            text = refusal
        finish_reason = getattr(choice, "finish_reason", None)
        return text + self._ending_notice(finish_reason, bool(text), max_tokens)

    def _chat_completion(
        self, model: str, max_tokens: int, temperature: float
    ) -> tuple[str, bool]:
        """
        Performs a non-streaming chat completion request to the OpenAI API.

        This method constructs the API request, sends it, and handles the
        response, including any potential tool calls.

        Args:
            model (str): The model to use.
            max_tokens (int): The maximum tokens for the response.
            temperature (float): The sampling temperature.

        Returns:
            tuple[str, bool]: A tuple containing the response content and a
            boolean indicating whether tool calls were handled.
        """

        params = self._build_params(model, max_tokens, temperature)

        # Make API call
        self.stats["total_requests"] += 1

        response: ChatCompletion = self.client.chat.completions.create(**params)

        # Update statistics
        self._record_usage(model, response.usage)

        # Handle function calling
        message = response.choices[0].message

        if message.tool_calls:
            # This engine only registers function tools, so the API can never
            # return the custom-tool variant of the tool-call union here.
            tool_response = self._handle_tool_calls(
                cast(List[ChatCompletionMessageToolCall], message.tool_calls),
                model, max_tokens, temperature,
                assistant_content=message.content,
            )
            return tool_response, True  # Tool calls were handled

        return self._reply_text(response.choices[0], max_tokens), False  # No tool calls

    def _chat_stream(
        self, model: str, max_tokens: int, temperature: float
    ) -> Iterator[tuple[str, bool]]:
        """
        Performs a streaming chat completion request to the OpenAI API.

        This method constructs the API request for a streaming response and
        yields each chunk as it arrives. It also reconstructs tool call
        information from the stream.

        Args:
            model (str): The model to use.
            max_tokens (int): The maximum tokens for the response.
            temperature (float): The sampling temperature.

        Yields:
            Iterator[tuple[str, bool]]: An iterator of tuples, where each
            contains a chunk of content and a boolean indicating if it's part
            of a tool response.
        """

        params = self._build_params(model, max_tokens, temperature)
        params["stream"] = True
        # Usage is only reported on request, in a last chunk that has no choices
        params["stream_options"] = {"include_usage": True}

        # Make API call
        self.stats["total_requests"] += 1

        stream = self.client.chat.completions.create(**params)

        # Collect streamed response
        tool_calls: List[Dict[str, Any]] = []
        content_parts = []
        usage = None
        finish_reason: Optional[str] = None

        chunk: ChatCompletionChunk
        for chunk in stream:
            usage = getattr(chunk, "usage", None) or usage
            if not chunk.choices:
                continue

            finish_reason = getattr(chunk.choices[0], "finish_reason", None) or finish_reason
            delta = chunk.choices[0].delta

            # Handle content
            if delta.content:
                content_parts.append(delta.content)
                yield delta.content, False

            # A refusal is streamed in its own field, with no content
            refusal = getattr(delta, "refusal", None)
            if isinstance(refusal, str) and refusal:
                content_parts.append(refusal)
                yield refusal, False

            # Handle tool calls
            if delta.tool_calls:
                for tc in delta.tool_calls:
                    # Build up tool calls incrementally
                    if tc.index >= len(tool_calls):
                        tool_calls.append({
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": "", "arguments": []}
                        })

                    if tc.function is not None:
                        if tc.function.name:
                            tool_calls[tc.index]["function"]["name"] = tc.function.name

                        if tc.function.arguments:
                            tool_calls[tc.index]["function"]["arguments"].append(tc.function.arguments)

        self._record_usage(model, usage)

        if not tool_calls:
            notice = self._ending_notice(finish_reason, bool(content_parts), max_tokens)
            if notice:
                yield notice, False

        # Handle tool calls if present
        if tool_calls:
            # Convert to proper format
            formatted_tool_calls = []
            for call in tool_calls:
                formatted_tool_calls.append(
                    ChatCompletionMessageToolCall(
                        id=call["id"],
                        type=call["type"],
                        function=Function(
                            name=call["function"]["name"],
                            arguments="".join(call["function"]["arguments"]),
                        )
                    )
                )

            # Process tool calls (preserving any streamed preamble text)
            tool_response = self._handle_tool_calls(
                formatted_tool_calls, model, max_tokens, temperature,
                assistant_content="".join(content_parts) or None,
            )

            yield "\n\n" + tool_response, True

    def _execute_single_tool_call(
        self,
        tool_call: ChatCompletionMessageToolCall
    ) -> Dict[str, Any]:
        """
        Internal helper to execute a single tool call and update state.
        This method is designed to be called sequentially to maintain history order.
        """
        function_name = tool_call.function.name

        # 1. Parse arguments
        try:
            function_args = json.loads(tool_call.function.arguments)
        except json.JSONDecodeError as e:
            error_msg = f"Error parsing tool arguments: {str(e)}"
            self.conversation.add_message(
                role="tool",
                content=json.dumps({"error": error_msg}, separators=(',', ':')),
                tool_call_id=tool_call.id,
                name=function_name,
            )
            return {"error": error_msg}

        # 2. Execute tool (blocking call). Callers only reach this after
        # _handle_tool_calls verified an executor is registered.
        assert self.tool_executor is not None
        try:
            result: ToolExecutionResult = self.tool_executor(function_name, function_args)
        except Exception as e:
            error_msg = f"Error executing tool {function_name}: {str(e)}"
            self.conversation.add_message(
                role="tool",
                content=json.dumps({"error": error_msg}, separators=(',', ':')),
                tool_call_id=tool_call.id,
                name=function_name,
            )
            return {"error": error_msg}

        # 3. Record metrics
        if function_name not in self.tool_metrics:
            self.tool_metrics[function_name] = ToolMetrics(tool_name=function_name)
        self.tool_metrics[function_name].record_execution(result)

        # 4. Update conversation
        result_dict = result.to_legacy_dict()
        self.conversation.add_message(
            role="tool",
            content=json.dumps(result_dict, separators=(',', ':')),
            tool_call_id=tool_call.id,
            name=function_name,
        )

        return result_dict

    def _handle_tool_calls(
        self,
        tool_calls: List[ChatCompletionMessageToolCall],
        model: str,
        max_tokens: int,
        temperature: float,
        assistant_content: Optional[str] = None,
    ) -> str:
        """
        Handles the execution of tool calls requested by the model.

        Args:
            assistant_content: Any assistant text emitted alongside the tool
                calls (e.g. a streamed preamble), preserved in history.
        """
        if not self.tool_executor:
            return "Error: Tool executor not configured"

        # Check recursion depth to prevent infinite loops
        self.tool_call_depth += 1
        if self.tool_call_depth > self.max_tool_call_depth:
            self.tool_call_depth -= 1
            return f"Error: Maximum tool call depth ({self.max_tool_call_depth}) exceeded."

        tool_results: Optional[List[Dict[str, Any]]] = None  # None until the calls are in history
        try:
            self.stats["tool_calls_made"] += len(tool_calls)

            # Wrap multiple message additions in batch_saves to optimize disk I/O
            with self.conversation.batch_saves():
                # Add assistant message with tool calls (preserving any preamble text)
                self.conversation.add_message(
                    role="assistant",
                    content=assistant_content or None,
                    tool_calls=[tc.model_dump() for tc in tool_calls],
                )

                tool_results = []

                # Execute tool calls
                if self.settings.parallel_tool_calls and len(tool_calls) > 1:
                    # Parallel execution (I/O bound tools)
                    with concurrent.futures.ThreadPoolExecutor() as executor:
                        # Submit only the tool execution itself to threads
                        # Parsing and state updates remain in main thread for safety
                        futures_map: Dict[str, Optional[concurrent.futures.Future]] = {}
                        for tc in tool_calls:
                            try:
                                args = json.loads(tc.function.arguments)
                                futures_map[tc.id] = executor.submit(
                                    self.tool_executor, tc.function.name, args
                                )
                            except json.JSONDecodeError:
                                futures_map[tc.id] = None # Will be handled during sequential collection

                        # Collect and update state in original order
                        for tc in tool_calls:
                            future = futures_map.get(tc.id)
                            if future is None:
                                # Handle parsing error or missing future
                                tool_results.append(self._execute_single_tool_call(tc))
                            else:
                                try:
                                    # Wait for parallel execution to finish
                                    result: ToolExecutionResult = future.result()

                                    # Process result (update metrics & conversation) in main thread
                                    if tc.function.name not in self.tool_metrics:
                                        self.tool_metrics[tc.function.name] = ToolMetrics(tool_name=tc.function.name)
                                    self.tool_metrics[tc.function.name].record_execution(result)

                                    result_dict = result.to_legacy_dict()
                                    self.conversation.add_message(
                                        role="tool",
                                        content=json.dumps(result_dict, separators=(',', ':')),
                                        tool_call_id=tc.id,
                                        name=tc.function.name,
                                    )
                                    tool_results.append(result_dict)
                                except Exception as e:
                                    # The tool already ran in its worker thread; re-executing
                                    # via _execute_single_tool_call would double-run a
                                    # side-effecting tool. Record the error for this call instead.
                                    error_msg = f"Error executing tool {tc.function.name}: {str(e)}"
                                    self.conversation.add_message(
                                        role="tool",
                                        content=json.dumps({"error": error_msg}, separators=(',', ':')),
                                        tool_call_id=tc.id,
                                        name=tc.function.name,
                                    )
                                    tool_results.append({"error": error_msg})
                else:
                    # Sequential execution (standard path)
                    for tool_call in tool_calls:
                        tool_results.append(self._execute_single_tool_call(tool_call))

            # Offer the tools again so the model can chain a dependent second
            # round. Runaway loops are bounded by tool_call_depth vs
            # max_tool_call_depth, enforced at the top of this method on re-entry.
            tool_params = self._build_params(model, max_tokens, temperature)
            if "tools" in tool_params and self.tool_call_depth >= self.max_tool_call_depth:
                # Another round would be refused, so have the model answer from
                # the results it already has rather than end on an error.
                tool_params["tool_choice"] = "none"

            self.stats["total_requests"] += 1
            response: ChatCompletion = self.client.chat.completions.create(**tool_params)

            # Update statistics
            self._record_usage(model, response.usage)

            # If the model asked for more tools, execute another round (bounded).
            followup_message = response.choices[0].message
            if followup_message.tool_calls:
                return self._handle_tool_calls(
                    cast(List[ChatCompletionMessageToolCall], followup_message.tool_calls),
                    model, max_tokens, temperature,
                    assistant_content=followup_message.content,
                )

            # Add the final response to conversation
            final_content = self._reply_text(response.choices[0], max_tokens)
            if final_content:
                self.conversation.add_message(role="assistant", content=final_content)

            return final_content
        except BaseException:
            # Ctrl-C mid-tool: the API rejects any history in which a tool call
            # has no result, so answer the ones that were still open.
            if tool_results is not None:
                with self.conversation.batch_saves():
                    for tc in tool_calls[len(tool_results):]:
                        self.conversation.add_message(
                            role="tool",
                            content=json.dumps(
                                {"error": "Tool call was interrupted; its outcome is unknown"},
                                separators=(',', ':'),
                            ),
                            tool_call_id=tc.id,
                            name=tc.function.name,
                        )
            raise
        finally:
            # Always decrement recursion depth, even if an exception occurred
            self.tool_call_depth -= 1

    def get_stats(self) -> Dict[str, Any]:
        """
        Retrieves the current usage statistics for the chat session.

        This includes both the statistics tracked by the ChatEngine (like API
        requests and costs) and the summary from the ConversationManager.

        Returns:
            Dict[str, Any]: A dictionary containing the usage statistics.
        """
        return {
            **self.stats,
            "conversation_summary": self.conversation.get_summary(),
            "tool_metrics": {
                name: metrics.to_dict()
                for name, metrics in self.tool_metrics.items()
            }
        }

    def reset(self, keep_system: bool = True):
        """
        Resets the chat engine's state.

        This method clears the conversation history and resets all the usage
        statistics, preparing the engine for a new conversation.

        Args:
            keep_system (bool, optional): Whether to keep the system prompt in
                the conversation history. Defaults to True.
        """
        self.conversation.clear_history(keep_system=keep_system)

        # Reset stats
        self.stats = {
            "total_requests": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cost": 0.0,
            "tool_calls_made": 0,
        }

        # Reset tool metrics
        self.tool_metrics = {}

    @classmethod
    def clear_client_cache(cls):
        """Clears the shared OpenAI client cache. Useful for testing."""
        cls._client_cache.clear()
