#!/usr/bin/env python3
"""
End-to-end behaviour of ChatEngine and its configuration: what is sent to the
API, what ends up in history, and what the user gets back.

Hermetic: the OpenAI client is replaced by FakeAPI, which plays back scripted
replies built from the SDK's own response models.
"""

import pytest
from openai.types.chat import ChatCompletion, ChatCompletionChunk

from ChatSystem.core.chat_engine import ChatEngine
from ChatSystem.core.config import Settings
from ChatSystem.core.conversation import ConversationManager
from ChatSystem.tools.tool_result import ToolExecutionResult, ToolStatus

TOOLS = [{"type": "function", "function": {"name": "scan", "description": "d", "parameters": {}}}]


class FakeAPI:
    """Plays back scripted replies; an exception in the script is raised."""

    def __init__(self, *script):
        self.script = list(script)
        self.requests = []
        self.chat = self.completions = self

    def create(self, **params):
        self.requests.append(params)
        reply = self.script.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return iter(reply) if params.get("stream") else reply


def reply(content=None, calls=(), finish_reason=None, refusal=None, usage=None):
    """A complete (non-streamed) API response. `calls` are tool-call ids."""
    message = {"role": "assistant", "content": content, "refusal": refusal}
    if calls:
        message["tool_calls"] = [
            {"id": c, "type": "function", "function": {"name": "scan", "arguments": "{}"}}
            for c in calls
        ]
    return ChatCompletion.model_validate({
        "id": "r", "object": "chat.completion", "created": 0, "model": "m", "usage": usage,
        "choices": [{
            "index": 0, "message": message,
            "finish_reason": finish_reason or ("tool_calls" if calls else "stop"),
        }],
    })


def chunk(finish_reason=None, usage=None, choices=True, **delta):
    """One event of a streamed response."""
    return ChatCompletionChunk.model_validate({
        "id": "r", "object": "chat.completion.chunk", "created": 0, "model": "m", "usage": usage,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}] if choices else [],
    })


def call_chunk(call_id):
    """A streamed event requesting one tool call."""
    return chunk(tool_calls=[{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": "scan", "arguments": "{}"},
    }])


def tokens(prompt, completion):
    return {
        "prompt_tokens": prompt, "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def make_settings(**kwargs):
    kwargs.setdefault("config_yaml_path", "/nonexistent-config.yaml")
    return Settings(_env_file=None, openai_api_key="sk-test", **kwargs)


def make_engine(*script, settings=None, conversation=None):
    engine = ChatEngine(
        settings=settings or make_settings(),
        conversation=conversation or ConversationManager(auto_save=False),
    )
    engine.client = FakeAPI(*script)
    engine.register_tools(TOOLS, lambda name, args: ToolExecutionResult(
        status=ToolStatus.SUCCESS, tool_name=name, duration=0.1, stdout="scan result"
    ))
    return engine


def ask(engine, message="hi", **kwargs):
    return "".join(engine.chat(message, **kwargs))


def history(engine):
    """The non-system conversation as (role, content) pairs."""
    return [(m.role, m.content) for m in engine.conversation.messages if m.role != "system"]


class TestOSeriesRequests:
    @pytest.mark.parametrize("model", ["o3-mini", "o3", "o4-mini", "o1"])
    @pytest.mark.parametrize("stream", [True, False])
    def test_tool_turn_never_sends_parallel_tool_calls(self, model, stream):
        first = [call_chunk("c1")] if stream else reply(calls=["c1"])
        engine = make_engine(first, reply("done"))

        assert ask(engine, model=model, stream=stream).strip() == "done"

        requests = engine.client.requests
        assert len(requests) == 2  # the turn, then the follow-up with the tool result
        assert all(r["tools"] == TOOLS for r in requests)
        assert not [r for r in requests if "parallel_tool_calls" in r]

        # The setting still reaches models that support it
        other = make_engine(reply("done"))
        ask(other, model="gpt-4o", stream=False)
        assert other.client.requests[0]["parallel_tool_calls"] is False
