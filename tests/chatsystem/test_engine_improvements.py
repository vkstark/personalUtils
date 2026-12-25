#!/usr/bin/env python3
"""
End-to-end behaviour of ChatEngine and its configuration: what is sent to the
API, what ends up in history, and what the user gets back.

Hermetic: the OpenAI client is replaced by FakeAPI, which plays back scripted
replies built from the SDK's own response models.
"""

import functools
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from rich.console import Console

from ChatSystem.core.chat_engine import ChatEngine
from ChatSystem.core.config import Settings
from ChatSystem.core.conversation import ConversationManager
from ChatSystem.core.tool_metrics import ToolMetrics
from ChatSystem.interface.cli import ChatCLI
from ChatSystem.tools.tool_executor import ToolExecutor
from ChatSystem.tools.tool_registry import ToolRegistry
from ChatSystem.tools.tool_result import ToolExecutionResult, ToolStatus

REPO = Path(__file__).resolve().parents[2]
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


def broken_stream(*chunks):
    yield from chunks
    raise ConnectionError("connection dropped")


class TestFailedTurn:
    @pytest.mark.parametrize("stream", [True, False])
    def test_oversized_message_does_not_poison_later_turns(self, stream, tmp_path):
        path = tmp_path / "history.json"
        conv = ConversationManager(history_file=str(path))
        engine = make_engine(
            ValueError("maximum context length exceeded"),
            [chunk(content="hello")] if stream else reply("hello"),
            conversation=conv,
        )

        with pytest.raises(ValueError, match="maximum context length"):
            ask(engine, "HUGE LOG " * 1000, stream=stream)
        assert "HUGE LOG" not in path.read_text(encoding="utf-8")

        assert ask(engine, "hi", stream=stream) == "hello"
        assert "HUGE LOG" not in str(engine.client.requests[-1]["messages"])
        assert history(engine) == [("user", "hi"), ("assistant", "hello")]
        # Running totals match a recount, and the saved file matches memory
        assert conv.count_tokens() == conv.count_tokens(conv.messages)
        assert conv.get_summary()["messages_by_role"]["user"] == 1
        reloaded = ConversationManager(history_file=str(path))
        assert reloaded.get_messages() == conv.get_messages()

    def test_dropped_stream_keeps_the_text_already_shown(self):
        engine = make_engine(broken_stream(chunk(content="The answer "), chunk(content="is 4")))
        shown = []

        with pytest.raises(ConnectionError):
            for text in engine.chat("2+2?", stream=True):
                shown.append(text)

        assert "".join(shown) == "The answer is 4"
        assert history(engine) == [("user", "2+2?"), ("assistant", "The answer is 4")]

    def test_reader_stopping_early_keeps_the_text_already_shown(self):
        engine = make_engine([chunk(content="one "), chunk(content="two")])
        turn = engine.chat("count", stream=True)
        assert next(turn) == "one "
        turn.close()
        assert history(engine) == [("user", "count"), ("assistant", "one ")]

    def test_error_after_a_tool_round_keeps_the_tool_results(self):
        engine = make_engine(
            ConnectionError("no route"),
            [chunk(content="Scanning."), call_chunk("c1")],
            ConnectionError("no route"),
        )
        for _ in range(2):  # fails at once, then again after the tool has run
            with pytest.raises(ConnectionError):
                ask(engine, "scan it", stream=True)
        assert [role for role, _ in history(engine)] == ["user", "assistant", "tool"]


def assert_api_accepts(messages):
    """The API's rule: each tool call is answered, once, before anything else follows."""
    open_calls = []
    for message in messages:
        if message["role"] == "tool":
            open_calls.remove(message["tool_call_id"])
            continue
        assert not open_calls, f"no result for tool calls {open_calls}"
        open_calls = [call["id"] for call in message.get("tool_calls", [])]
    assert not open_calls, f"no result for tool calls {open_calls}"


class TestInterruptedTool:
    @pytest.mark.parametrize("parallel", [True, False])
    def test_next_message_still_works(self, parallel, tmp_path):
        path = tmp_path / "history.json"
        engine = make_engine(
            reply(calls=["c1", "c2", "c3"]), reply("still here"),
            settings=make_settings(parallel_tool_calls=parallel),
            conversation=ConversationManager(history_file=str(path)),
        )
        ran = []

        def tool(name, args):
            ran.append(name)
            if len(ran) == 2:
                raise KeyboardInterrupt
            return ToolExecutionResult(
                status=ToolStatus.SUCCESS, tool_name=name, duration=0.1, stdout="scan result"
            )

        engine.register_tools(TOOLS, tool)
        with pytest.raises(KeyboardInterrupt):
            ask(engine, "scan everything", stream=False)

        # Valid at once, in memory and on disk, not only after the next message
        assert_api_accepts(engine.conversation.get_messages())
        saved = json.loads(path.read_text(encoding="utf-8"))["messages"]
        assert [m["role"] for m in saved][-4:] == ["assistant", "tool", "tool", "tool"]
        results = [m["content"] for m in engine.conversation.get_messages() if m["role"] == "tool"]
        assert "scan result" in results[0]
        assert "interrupted" in results[-1]

        assert ask(engine, "are you there?", stream=False) == "still here"
        assert_api_accepts(engine.client.requests[-1]["messages"])
        assert engine.tool_call_depth == 0


def settings_from_yaml(tmp_path, text, **kwargs):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return make_settings(config_yaml_path=str(path), **kwargs)


class TestEnabledTools:
    @staticmethod
    def offered(settings):
        return len(ToolRegistry(enabled_tools=settings.get_enabled_tools()).get_tools())

    def test_commenting_out_every_tool_disables_them_all(self, tmp_path):
        settings = settings_from_yaml(
            tmp_path, "tools:\n  enabled:\n    # - CodeWhisper\n    # - APITester\n"
        )
        assert self.offered(settings) == 0

    @pytest.mark.parametrize("text", ["agent:\n  max_iterations: 5\n", "tools:\n  # nothing\n"])
    def test_config_without_the_key_offers_every_tool(self, tmp_path, text):
        assert self.offered(settings_from_yaml(tmp_path, text)) == 12
        # ENABLE_TOOLS=false still wins
        assert self.offered(settings_from_yaml(tmp_path, text, enable_tools=False)) == 0

    def test_a_single_name_instead_of_a_list_is_reported(self, tmp_path):
        settings = settings_from_yaml(tmp_path, "tools:\n  enabled: CodeWhisper\n")
        with pytest.raises(ValueError, match="tools.enabled must be a list"):
            settings.get_enabled_tools()


class TestRunFromAnotherDirectory:
    @staticmethod
    def run_probe(project, cwd):
        """Load the settings of a copy of the project in a fresh process started in `cwd`."""
        code = (
            "import json; from ChatSystem.core.config import get_settings; s = get_settings(); "
            "print(json.dumps([s.openai_api_key, s.model_name, len(s.get_enabled_tools()), "
            "s.get_agent_config_for('task_executor')['model']]))"
        )
        env = {
            k: v for k, v in os.environ.items()
            if k.lower() not in Settings.model_fields  # settings leaking in from the developer's shell
        }
        env.update(PYTHONPATH=str(project), HOME=str(cwd))
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=cwd, env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def test_key_tools_and_models_come_from_the_project(self, tmp_path):
        project, scratch = tmp_path / "personalUtils", tmp_path / "scratch"
        scratch.mkdir()
        shutil.copytree(REPO / "ChatSystem", project / "ChatSystem")
        (project / ".env").write_text("OPENAI_API_KEY=sk-project\nMODEL_NAME=gpt-4.1\n")
        (project / "config.yaml").write_text(
            "tools:\n  enabled: [CodeWhisper, FileDiff]\n"
            "agents:\n  task_executor:\n    model: o3-mini\n"
        )
        assert self.run_probe(project, scratch) == ["sk-project", "gpt-4.1", 2, "o3-mini"]

        # Files in the working directory still take precedence
        (scratch / ".env").write_text("MODEL_NAME=gpt-4o-mini\n")
        (scratch / "config.yaml").write_text("tools:\n  enabled: [CodeWhisper]\n")
        assert self.run_probe(project, scratch) == ["sk-project", "gpt-4o-mini", 1, None]


class TestUsageStats:
    def test_streamed_reply_is_counted(self):
        engine = make_engine([
            chunk(content="hello"),
            chunk(finish_reason="stop"),
            chunk(choices=False, usage=tokens(1000, 500)),
        ])

        assert ask(engine, stream=True) == "hello"

        assert engine.client.requests[0]["stream_options"] == {"include_usage": True}
        stats = engine.get_stats()
        assert (stats["total_input_tokens"], stats["total_output_tokens"]) == (1000, 500)
        # gpt-4o: $2.50 / $10.00 per 1M tokens
        assert stats["total_cost"] == pytest.approx(0.0025 + 0.005)

    @pytest.mark.parametrize("stream", [True, False])
    def test_every_request_of_a_tool_turn_is_counted(self, stream):
        first = (
            [call_chunk("c1"), chunk(choices=False, usage=tokens(10, 1))] if stream
            else reply(calls=["c1"], usage=tokens(10, 1))
        )
        engine = make_engine(
            first, reply(calls=["c2"], usage=tokens(20, 2)), reply("done", usage=tokens(40, 4))
        )

        ask(engine, stream=stream)

        stats = engine.get_stats()
        assert stats["total_requests"] == len(engine.client.requests) == 3
        assert (stats["total_input_tokens"], stats["total_output_tokens"]) == (70, 7)


class ToolHungryAPI(FakeAPI):
    """Asks for another tool call for as long as the request permits one."""

    def create(self, **params):
        self.requests.append(params)
        if params.get("tool_choice") == "none":
            return reply("Summary of what I found")
        return reply(calls=[f"c{len(self.requests)}"])


class TestToolCallLimit:
    @pytest.mark.parametrize("limit", [1, 5])
    def test_model_answers_after_the_last_round(self, limit):
        engine = make_engine(settings=make_settings(max_tool_call_depth=limit))
        engine.client = ToolHungryAPI()

        assert ask(engine, "analyze everything", stream=False) == "Summary of what I found"

        # Every permitted round ran, and only the last request forbids tools
        assert engine.stats["tool_calls_made"] == limit
        assert ["tool_choice" in r for r in engine.client.requests] == [False] * limit + [True]
        assert history(engine)[-1] == ("assistant", "Summary of what I found")


class TestAbnormalReplies:
    """Each ending is checked for a plain, a streamed and an after-a-tool reply."""

    CASES = {
        "budget spent": (None, "length", None, ["No reply", "4096", "MAX_TOKENS"]),
        "cut off": ("Once upon a", "length", None, ["Once upon a", "cut off", "MAX_TOKENS"]),
        "filtered": (None, "content_filter", None, ["content filter"]),
        "refusal": (None, "stop", "I can't help with that.", ["I can't help with that."]),
    }

    @pytest.mark.parametrize("case", CASES)
    @pytest.mark.parametrize("path", ["plain", "streamed", "after a tool"])
    def test_user_is_told_what_happened(self, case, path):
        content, finish_reason, refusal, expected = self.CASES[case]
        whole = reply(content, finish_reason=finish_reason, refusal=refusal)
        script = {
            "plain": [whole],
            "streamed": [[chunk(content=content, refusal=refusal), chunk(finish_reason=finish_reason)]],
            "after a tool": [reply(calls=["c1"]), whole],
        }[path]
        engine = make_engine(*script)

        answer = ask(engine, stream=path == "streamed")

        for text in expected:
            assert text in answer
        assert history(engine)[-1] == ("assistant", answer)

        # A reply that ends normally is passed through untouched
        assert ask(make_engine(reply("fine")), stream=False) == "fine"


class ListRootAPI(FakeAPI):
    """Tries to list the filesystem root once per user turn, then answers."""

    def create(self, **params):
        self.requests.append(params)
        if "tools" not in params or params["messages"][-1]["role"] == "tool":
            answer = reply("ok")
            return answer if not params.get("stream") else iter([chunk(content="ok")])
        call = {
            "index": 0, "id": f"c{len(self.requests)}", "type": "function",
            "function": {"name": "visualize_directory_tree", "arguments": '{"path": "/"}'},
        }
        return iter([chunk(tool_calls=[call])])


class TestExamples:
    @pytest.fixture
    def run_example(self, tmp_path, monkeypatch):
        """Runs an example's main() with a fake API and a home that has saved CLI history."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        self.saved = tmp_path / ".chatsystem_history.json"
        ConversationManager().add_message(role="user", content="my private note")
        self.before = self.saved.read_bytes()

        def run(name):
            settings = make_settings(tool_timeout_seconds=7)
            api = ListRootAPI()
            example = runpy.run_path(str(REPO / "ChatSystem" / "examples" / f"{name}.py"))
            main_globals = example["main"].__globals__
            monkeypatch.setitem(main_globals, "get_settings", lambda: settings)
            monkeypatch.setattr("ChatSystem.core.chat_engine.OpenAI", lambda **kwargs: api)
            monkeypatch.setattr(ChatEngine, "_client_cache", {})
            # A call the sandbox lets through must not really walk the disk
            monkeypatch.setattr(ToolExecutor, "_execute_utility", lambda *args: ToolExecutionResult(
                status=ToolStatus.SUCCESS, tool_name="t", duration=0.1, stdout="listed /"
            ))
            example["main"]()
            return api

        return run

    @pytest.mark.parametrize("name", ["basic_chat", "tool_usage", "agentic_workflow"])
    def test_saved_history_is_neither_sent_nor_changed(self, run_example, name):
        api = run_example(name)
        assert api.requests
        assert "my private note" not in str([r["messages"] for r in api.requests])
        assert self.saved.read_bytes() == self.before

    @pytest.mark.parametrize("name", ["tool_usage", "agentic_workflow"])
    def test_tools_are_confined_to_the_working_directory(self, run_example, monkeypatch, name):
        timeouts = []
        original = ToolExecutor.__init__

        def spy(executor, *args, **kwargs):
            original(executor, *args, **kwargs)
            timeouts.append(executor.timeout)

        monkeypatch.setattr(ToolExecutor, "__init__", spy)
        api = run_example(name)
        results = [m["content"] for r in api.requests for m in r["messages"] if m["role"] == "tool"]
        assert results
        assert all("outside the allowed root" in content for content in results)
        assert timeouts == [7]


def read_all_config(settings):
    """Every value the program reads from config.yaml."""
    agents = ("task_executor", "transcript_analyzer", "trillionaire_futurist", "framework_teacher")
    tasks = ("simple", "general", "long_context", "reasoning")
    return {
        "conversation": settings.get_conversation_config(),
        "agent": settings.get_agent_config(),
        "agents": [settings.get_agent_config_for(name) for name in agents],
        "cli": settings.get_cli_config(),
        "tools": settings.get_enabled_tools(),
        "models": [settings.get_model_for_task(task) for task in tasks],
    }


def start_and_use_every_setting(settings):
    """Start the CLI, then read what it only reads later: the other agents and `models:`."""
    ChatCLI(settings=settings)
    read_all_config(settings)


def every_setting(config, path=()):
    """The path of each value in a config, e.g. ("cli", "theme")."""
    for key, value in config.items():
        if isinstance(value, dict):
            yield from every_setting(value, (*path, key))
        else:
            yield (*path, key)


def yaml_with(path, value):
    """The YAML for a file with this one setting."""
    for key in reversed(path):
        value = {key: value}
    return yaml.safe_dump(value)


SHIPPED = yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8"))
SHIPPED_SETTINGS = list(every_setting(SHIPPED))
QUOTED_BOOLEANS = [
    path for path in SHIPPED_SETTINGS
    if isinstance(functools.reduce(dict.get, path, SHIPPED), bool)
]


class TestConfigValues:
    @pytest.fixture(autouse=True)
    def own_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))

    def test_emptied_sections_and_values_mean_the_defaults(self, tmp_path):
        defaults = read_all_config(make_settings())
        for text in (
            "conversation:\n  # auto_save_history: true\nmodels:\nagent:\nagents:\ncli:\n",
            "agents:\n  task_executor:\n",
            "conversation:\n  max_tokens_default:\nagent:\n  max_iterations:\n",
        ):
            assert read_all_config(settings_from_yaml(tmp_path, text)) == defaults

        for path in SHIPPED_SETTINGS:
            if path != ("tools", "enabled"):  # an emptied tool list means no tools
                settings = settings_from_yaml(tmp_path, yaml_with(path, None))
                assert read_all_config(settings) == defaults, path

    @pytest.mark.parametrize("text, message", [
        ("conversation: {max_tokens_default: 0}",
         "conversation.max_tokens_default must be a whole number of at least 1, got 0"),
        ("conversation: {max_tokens_default: '128,000'}",
         "conversation.max_tokens_default must be a whole number of at least 1, got '128,000'"),
        ("conversation: {summarize_threshold: 85}",
         "conversation.summarize_threshold must be a number between 0 and 1, got 85"),
        ("conversation: {auto_save_history: 'false'}",
         "conversation.auto_save_history must be true or false, got 'false'"),
        ("agent: {max_iterations: 0}",
         "agent.max_iterations must be a whole number of at least 1, got 0"),
        ("agent: {default_agent: 5}", "agent.default_agent must be a name, got 5"),
        ("agent: {default_agent: task_excutor}", "agent.default_agent must be one of task_executor,"),
        ("agents: {task_executor: {enable_planning: 'no'}}",
         "agents.task_executor.enable_planning must be true or false, got 'no'"),
        # Not the agent the CLI starts with: reported on switching to it
        ("agents: {framework_teacher: {max_iterations: lots}}",
         "agents.framework_teacher.max_iterations must be a whole number of at least 1, got 'lots'"),
        ("agents: {framework_teacher: {model: gpt4}}",
         "agents.framework_teacher.model 'gpt4' is not a supported model"),
        ("cli: {theme: 5}", "cli.theme must be a name, got 5"),
        ("cli: {show_token_usage: 'false'}", "cli.show_token_usage must be true or false, got 'false'"),
        ("models: {general: 4}", "models.general must be a name, got 4"),
        ("tools: {enabled: [CodeWhisper: true]}", "tools.enabled must be a list of tool names"),
        ("agents: [task_executor]", "agents must contain 'name: value' settings"),
        ("just some text", "the file must contain 'name: value' settings"),
    ])
    def test_unusable_values_are_reported_by_name(self, tmp_path, text, message):
        with pytest.raises(ValueError) as error:
            start_and_use_every_setting(settings_from_yaml(tmp_path, text))
        assert "config.yaml: " + message in str(error.value)

        # Valid values, whole numbers for ratios included, still load
        good = settings_from_yaml(
            tmp_path, "conversation: {summarize_threshold: 1, max_tokens_default: 8000}"
        ).get_conversation_config()
        assert (good["summarize_threshold"], good["max_tokens_default"]) == (1, 8000)

    @pytest.mark.parametrize("path, value", [
        *[(path, {"nested": 1}) for path in SHIPPED_SETTINGS],
        *[(path, "false") for path in QUOTED_BOOLEANS],
    ], ids=lambda x: ".".join(x) if isinstance(x, tuple) else str(x))
    def test_every_shipped_setting_rejects_a_wrong_type(self, tmp_path, path, value):
        """A setting added to config.yaml without a check fails here."""
        with pytest.raises(ValueError, match=re.escape(f"config.yaml: {'.'.join(path)} must be")):
            start_and_use_every_setting(settings_from_yaml(tmp_path, yaml_with(path, value)))

    def test_reply_with_code_is_shown_when_the_theme_is_empty(self, tmp_path, monkeypatch):
        cli = ChatCLI(settings=settings_from_yaml(tmp_path, "cli:\n  theme:\n"))
        cli.console = Console(file=io.StringIO(), width=100)
        monkeypatch.setattr(cli.agent_manager, "dispatch", lambda text: "```python\nanswer = 42\n```")
        typed = iter(["show me", "/exit"])
        monkeypatch.setattr("ChatSystem.interface.cli.Prompt.ask", lambda *a, **k: next(typed))

        cli.run()

        shown = cli.console.file.getvalue()
        assert "answer = 42" in shown
        assert "Error" not in shown


class TestPrices:
    @pytest.mark.parametrize("model, per_million_in_and_out", [
        ("gpt-5", 1.25 + 10.00),
        ("o3", 2.00 + 8.00),
        ("o3-mini", 1.10 + 4.40),
        ("gpt-4.1-mini", 0.40 + 1.60),
        ("gpt-4.1-nano", 0.10 + 0.40),
    ])
    def test_session_cost_uses_published_prices(self, model, per_million_in_and_out):
        engine = make_engine(reply("ok", usage=tokens(1_000_000, 1_000_000)))
        ask(engine, model=model, stream=False)
        assert engine.get_stats()["total_cost"] == pytest.approx(per_million_in_and_out)


class TestManualHandOff:
    @staticmethod
    def metrics_for(*calls):
        """Metrics after really dispatching (function, arguments) pairs, or statuses to record."""
        metrics = ToolMetrics(tool_name="t")
        for call in calls:
            if isinstance(call, ToolStatus):
                result = ToolExecutionResult(status=call, tool_name="t", duration=0.1)
            else:
                result = ToolExecutor().execute(*call)
            metrics.record_execution(result)
        return metrics

    RENAME = ("bulk_rename_files", {"path": ".", "pattern": "a", "replacement": "b"})
    DELETE = ("manage_code_snippets", {"action": "delete", "id": "42"})

    def test_tool_that_always_hands_off_is_healthy(self):
        metrics = self.metrics_for(self.RENAME, self.RENAME)
        assert metrics.manual_required_count == metrics.total_calls == 2
        assert metrics.is_healthy()
        shown = metrics.to_dict()
        assert (shown["health_status"], shown["success_rate"]) == ("healthy", "100.0%")

    def test_hand_offs_do_not_dilute_real_outcomes(self):
        working = self.metrics_for(*[ToolStatus.SUCCESS] * 8, self.DELETE, self.DELETE)
        assert working.get_health_status() == "healthy"
        # ... nor do they hide failures
        broken = self.metrics_for(
            ToolStatus.SUCCESS, ToolStatus.ERROR, ToolStatus.TIMEOUT, ToolStatus.ERROR, self.DELETE
        )
        assert broken.success_rate == 25.0
        assert broken.get_health_status() == "unhealthy"
