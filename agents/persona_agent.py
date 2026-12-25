"""
Shared request path for the persona agents.

TranscriptAnalyzer, TrillionaireFuturist and FrameworkTeacher differ only in
their persona and prompts. Everything between "here is a prompt" and "here is
the answer" lives here, so each agent applies the same rules.
"""

import re
from contextlib import contextmanager
from typing import Iterator, Optional

from ChatSystem.core.chat_engine import ChatEngine
from ChatSystem.core.config import Settings, get_settings

from .persona import PERSONA_EVICTION_PREFIXES, PERSONA_MARKER_PREFIX, persona_message

# ChatEngine reports these outcomes as the response text. A reply that has text
# before such a note was cut short but is still an answer.
_NO_ANSWER = re.compile(
    r"Error: (?P<error>Tool executor not configured|Maximum tool call depth \(\d+\) exceeded)\.?"
    r"|\[(?P<note>No reply: [^\n]+|Reply stopped by the API's content filter\.)\]"
)


class PersonaAgent:
    """
    Base class for agents defined by a fixed system persona.

    Subclasses set `AGENT_KEY` (the matching AgentType value) and
    `SYSTEM_PERSONA`, and send their prompts through `_ask()`.
    """

    AGENT_KEY: str = ""
    SYSTEM_PERSONA: str = ""

    def __init__(
        self,
        chat_engine: Optional[ChatEngine] = None,
        settings: Optional[Settings] = None,
        max_iterations: int = 3,
        model: Optional[str] = None
    ):
        """
        Initializes the agent and adds its persona to the conversation.

        Args:
            chat_engine (Optional[ChatEngine], optional): The chat engine for
                LLM interactions. If None, one is created from `settings`.
            settings (Optional[Settings], optional): Application settings. If
                None, those of `chat_engine` are used, or else the defaults.
            max_iterations (int, optional): The maximum number of tool-call
                rounds per request. The engine's own `max_tool_call_depth`
                still applies if it is lower. Defaults to 3.
            model (Optional[str], optional): Model for every request. If None,
                the configured model for the kind of request is used.
        """
        self.settings = settings or getattr(chat_engine, "settings", None) or get_settings()
        self.chat_engine = chat_engine or ChatEngine(settings=self.settings)
        self.max_iterations = max_iterations
        self.model = model

        # Set the system persona (idempotent — history may already contain it)
        self.chat_engine.conversation.ensure_system_message(self._persona())

    def _persona(self) -> str:
        """The marked persona message, identical to the one AgentManager injects."""
        return persona_message(self.AGENT_KEY, self.SYSTEM_PERSONA)

    @contextmanager
    def _only_own_persona(self) -> Iterator[None]:
        """
        Makes this agent's persona the only one in the conversation for a request.

        Engines can be shared between agents, and a history file reloaded from
        disk carries the persona of whichever agent used it last. Other agents'
        personas are put back afterwards because they may still be in use.
        """
        conversation = self.chat_engine.conversation
        persona = self._persona()
        present = [
            m.content for m in conversation.messages
            if m.role == "system" and m.content
            and m.content.startswith(PERSONA_EVICTION_PREFIXES)
        ]
        if present == [persona]:
            yield
            return

        own_marker = persona.split("\n", 1)[0]
        others = [
            content for content in present
            if content.startswith(PERSONA_MARKER_PREFIX) and not content.startswith(own_marker)
        ]
        with conversation.batch_saves():
            conversation.remove_system_messages_by_prefix(PERSONA_EVICTION_PREFIXES)
            conversation.ensure_system_message(persona)
        try:
            yield
        finally:
            with conversation.batch_saves():
                for content in others:
                    conversation.ensure_system_message(content)

    @contextmanager
    def _without_tools(self) -> Iterator[None]:
        """Offers the model no tools for the length of a request."""
        engine = self.chat_engine
        tools = engine.tools
        engine.tools = []
        try:
            yield
        finally:
            engine.tools = tools

    @contextmanager
    def _limited_tool_rounds(self) -> Iterator[None]:
        """Applies `max_iterations` to the engine for the length of a request."""
        engine = self.chat_engine
        engine_limit = engine.max_tool_call_depth
        if self.max_iterations is not None:  # None: an empty `max_iterations:` in config.yaml
            engine.max_tool_call_depth = min(engine_limit, max(self.max_iterations, 1))
        try:
            yield
        finally:
            engine.max_tool_call_depth = engine_limit

    def _ask(self, prompt: str, task_type: str) -> str:
        """
        Sends one prompt to the LLM as this agent and returns its answer.

        Args:
            prompt (str): The complete user message to send.
            task_type (str): The model tier to use when the agent has no
                explicit model (a key of the `models` block in config.yaml).

        Returns:
            str: The model's answer.

        Raises:
            RuntimeError: If the engine produced no answer.
        """
        with self._only_own_persona(), self._limited_tool_rounds():
            # Consume the iterator (single yield for non-streaming)
            response = "".join(self.chat_engine.chat(
                message=prompt,
                stream=False,
                model=self.model or self.settings.get_model_for_task(task_type)
            ))

        if not response.strip():
            raise RuntimeError("The model returned an empty response")
        failure = _NO_ANSWER.fullmatch(response.strip())
        if failure:
            raise RuntimeError(failure.group("note") or
                               f"The request was not completed: {failure.group('error')}")
        return response
