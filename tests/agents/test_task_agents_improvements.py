"""
Task executor, planner and agent manager behaviour as a chat user sees it.

These drive the real ChatEngine, so the tool loop, the history and the planner
interact as in production; only the OpenAI client is scripted.
"""

import json
from types import SimpleNamespace

from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)

from ChatSystem.core.chat_engine import ChatEngine
from ChatSystem.core.config import Settings
from ChatSystem.core.conversation import ConversationManager
from ChatSystem.tools.tool_result import ToolExecutionResult, ToolStatus
from agents.task_executor.executor import AgentExecutor


class _ScriptedClient:
    """Answers each API request with the next scripted reply.

    A reply is the assistant text, a list of (tool name, arguments) pairs the
    model wants to call, or an exception to raise.
    """

    def __init__(self, replies):
        self._replies = list(replies)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **params):
        self.requests.append(params)
        reply = self._replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        content, tool_calls = reply, None
        if isinstance(reply, list):
            content = None
            tool_calls = [
                ChatCompletionMessageToolCall(
                    id=f"call_{len(self.requests)}_{i}",
                    type="function",
                    function=Function(name=name, arguments=json.dumps(arguments)),
                )
                for i, (name, arguments) in enumerate(reply)
            ]
        message = SimpleNamespace(content=content, tool_calls=tool_calls)
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=message)])

    def prompts(self):
        """The latest user message of every request, in order."""
        return [
            [m["content"] for m in request["messages"] if m["role"] == "user"][-1]
            for request in self.requests
        ]


def _engine(replies, tools=None, **settings):
    """A real ChatEngine; `tools` maps a tool name to a function of its arguments."""
    tools = tools or {}
    engine = ChatEngine(
        settings=Settings(openai_api_key="task-agents-test-key", stream_responses=False, **settings),
        conversation=ConversationManager(model="gpt-4o", auto_save=False),
    )
    engine.client = _ScriptedClient(replies)
    engine.register_tools(
        [{"type": "function", "function": {"name": name}} for name in tools],
        lambda name, arguments: tools[name](arguments),
    )
    return engine


def _result(status=ToolStatus.SUCCESS, **fields):
    return ToolExecutionResult(status=status, duration=0.0, tool_name="tool", **fields)


def _step(number, description, dependencies=(), tool=None):
    return {
        "step_number": number,
        "description": description,
        "tool_needed": tool,
        "dependencies": list(dependencies),
    }


def _plan(*steps):
    return json.dumps({"steps": list(steps)})


def _run(engine, request="Do the job", **kwargs):
    """Run one multi-step task; returns (text shown to the user, executor)."""
    executor = AgentExecutor(chat_engine=engine, **kwargs)
    return executor.execute_task(request, use_planning=True), executor


class TestStepAnswers:
    def test_long_answer_is_returned_whole(self):
        answer = "Found these TODOs: " + ", ".join(f"item {n}" for n in range(200))
        output, _ = _run(_engine([_plan(_step(1, "List the TODOs")), answer]))
        assert answer in output

    def test_multi_line_answer_keeps_its_markdown_block(self):
        answer = "| file | todos |\n|---|---|\n" + "\n".join(
            f"| f{n}.py | {n} |" for n in range(50))
        output, _ = _run(_engine([_plan(_step(1, "Tabulate the TODOs")), answer]))
        assert f"\n\n{answer}\n" in output


class TestPlanningCall:
    def test_no_tool_is_offered_or_run_while_planning(self):
        engine = _engine(
            [_plan(_step(1, "Convert a.json", tool="convert")),
             [("convert", {"path": "a.json"})], "Converted."],
            tools={"convert": lambda arguments: _result(stdout="ok")},
        )
        output, _ = _run(engine)
        planning, execution = engine.client.requests[:2]
        assert "tools" not in planning
        assert [t["function"]["name"] for t in execution["tools"]] == ["convert"]
        assert "Converted." in output

    def test_tools_are_reattached_when_planning_fails(self):
        engine = _engine(
            [ConnectionError("offline")],
            tools={"convert": lambda arguments: _result(stdout="ok")},
        )
        try:
            _run(engine)
        except ConnectionError:
            pass
        assert "tools" not in engine.client.requests[0]
        assert [t["function"]["name"] for t in engine.tools] == ["convert"]
