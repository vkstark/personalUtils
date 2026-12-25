"""
Task executor, planner and agent manager behaviour as a chat user sees it.

These drive the real ChatEngine, so the tool loop, the history and the planner
interact as in production; only the OpenAI client is scripted.
"""

import io
import json
from types import SimpleNamespace

import pytest
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)
from rich.console import Console

from ChatSystem.core.chat_engine import ChatEngine
from ChatSystem.core.config import Settings
from ChatSystem.core.conversation import ConversationManager
from ChatSystem.interface.cli import ChatCLI
from ChatSystem.tools.tool_result import ToolExecutionResult, ToolStatus
from agents.agent_manager import AgentManager, AgentType
from agents.task_executor.executor import AgentExecutor
from agents.task_executor.planner import TaskPlanner


class _ScriptedClient:
    """Answers each API request with the next scripted reply.

    A reply is the assistant text, a list of (tool name, arguments) pairs the
    model wants to call, an exception to raise, or a (text, finish_reason) tuple.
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
        finish_reason = "stop"
        if isinstance(reply, tuple):
            reply, finish_reason = reply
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
        choice = SimpleNamespace(message=message, finish_reason=finish_reason)
        return SimpleNamespace(usage=None, choices=[choice])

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


class TestToolRetryWithinAStep:
    @staticmethod
    def _convert(arguments):
        if arguments["path"] == "typo.json":
            return _result(ToolStatus.ERROR, error_message="typo.json: not found")
        return _result(stdout="converted")

    def _run_step(self, *rounds, replies=()):
        """Step 1 makes the given rounds of convert() calls; step 2 depends on it."""
        engine = _engine(
            [_plan(_step(1, "Convert the files", tool="convert"),
                   _step(2, "Delete the originals", [1]))]
            + [[("convert", {"path": path}) for path in paths] for paths in rounds]
            + ["Converted.", *replies],
            tools={"convert": self._convert},
        )
        output, executor = _run(engine)
        return engine, output, [s.status for s in executor.planner.plans[-1].steps]

    def test_successful_retry_lets_the_plan_continue(self):
        engine, output, statuses = self._run_step(
            ["typo.json"], ["a.json"], replies=["DONE", "Deleted."])
        assert statuses == ["done", "done"]
        assert "Deleted." in output
        # The check itself must not be able to run anything.
        assert "tools" not in engine.client.requests[4]
        assert "typo.json: not found" in engine.client.prompts()[4]

    def test_recovered_failure_stays_visible(self):
        _, output, _ = self._run_step(["typo.json"], ["a.json"], replies=["DONE", "Deleted."])
        assert "typo.json: not found" in output
        assert "1 tool call(s) failed" in output
        assert "completed successfully" not in output

    @pytest.mark.parametrize("verdict", ["INCOMPLETE: typo.json is missing", "Deleted.", ""])
    def test_success_on_another_file_does_not_hide_a_failure(self, verdict):
        # Not a corrected call but the next file: the originals must survive.
        engine, output, statuses = self._run_step(["typo.json"], ["b.json"], replies=[verdict])
        assert statuses == ["failed", "pending"]
        assert "Error: typo.json: not found" in output
        assert "Delete the originals" not in engine.client.prompts()

    def test_repeating_the_same_call_needs_no_check(self):
        results = [_result(ToolStatus.TIMEOUT, error_message="timed out"), _result(stdout="ok")]
        engine = _engine(
            [_plan(_step(1, "Convert"), _step(2, "Report", [1])),
             [("convert", {"path": "a.json"})], [("convert", {"path": "a.json"})],
             "Converted.", "Reported."],
            tools={"convert": lambda arguments: results.pop(0)},
        )
        output, _ = _run(engine)
        assert "Reported." in output
        assert "timed out" in output

    def test_only_the_retried_failure_is_forgiven(self):
        assert self._run_step(["typo.json"], ["a.json"], replies=["DONE", "Deleted."])[2] == [
            "done", "done"]
        # Same round: not a retry. Two failures, one success: one is unresolved.
        assert self._run_step(["typo.json", "a.json"])[2] == ["failed", "pending"]
        assert self._run_step(["typo.json", "typo.json"], ["a.json"])[2] == ["failed", "pending"]


class TestStepsWithoutAnAnswer:
    def test_step_stopped_by_the_tool_call_limit_fails(self):
        look = [("look", {})]
        engine = _engine(
            [_plan(_step(1, "Look around", tool="look")), look, look],
            tools={"look": lambda arguments: _result(stdout="more")},
            max_tool_call_depth=1,
        )
        output, executor = _run(engine)
        step = executor.planner.plans[-1].steps[0]
        assert step.status == "failed"
        assert step.error_message == "Maximum tool call depth (1) exceeded."
        assert "completed successfully" not in output

    def test_empty_response_fails_the_step(self):
        output, executor = _run(_engine([_plan(_step(1, "Think"), _step(2, "Use it")), ""]))
        assert [s.status for s in executor.planner.plans[-1].steps] == ["failed", "pending"]
        assert "empty response" in output
        assert "completed successfully" not in output

    @pytest.mark.parametrize("reply, reason", [
        ((None, "length"), "No reply: the model used all"),
        (("Half of the ans", "length"), "Reply cut off at the"),
        (("Some of it", "content_filter"), "Reply stopped by the API's content filter."),
    ])
    @pytest.mark.parametrize("tool_first", [False, True])
    def test_reply_cut_short_by_the_api_fails_the_step(self, reply, reason, tool_first):
        rounds = [[("look", {})]] if tool_first else []
        output, executor = _run(_engine(
            [_plan(_step(1, "Think"), _step(2, "Use it")), *rounds, reply],
            tools={"look": lambda arguments: _result(stdout="seen")},
        ))
        steps = executor.planner.plans[-1].steps
        assert [s.status for s in steps] == ["failed", "pending"]
        assert steps[0].error_message.startswith(reason)
        assert "completed successfully" not in output
        # What did arrive is still shown.
        assert (reply[0] or "") in output

    def test_answer_that_quotes_such_a_notice_is_a_normal_answer(self):
        answer = "[Reply cut off at the 5-token limit.] is printed when MAX_TOKENS is too low."
        output, _ = _run(_engine([_plan(_step(1, "Explain the notice")), answer]))
        assert "completed successfully" in output


class TestFailedAgentSwitch:
    def test_previous_agent_keeps_answering(self, tmp_path):
        config = tmp_path / "config.yaml"
        config.write_text("agents:\n  framework_teacher:\n    model: gpt-typo\n")
        manager = AgentManager(
            settings=Settings(openai_api_key="task-agents-test-key", config_yaml_path=str(config)))
        manager.set_current_agent(AgentType.TASK_EXECUTOR, chat_engine=_engine(["Hi!"]))

        with pytest.raises(ValueError, match="gpt-typo"):
            manager.set_current_agent(AgentType.FRAMEWORK_TEACHER, chat_engine=_engine([]))

        assert manager.dispatch("hello") == "Hi!"
        assert manager.current_agent_type is AgentType.TASK_EXECUTOR


class TestLooselyFormattedPlans:
    @staticmethod
    def _parse(response):
        plan = TaskPlanner(_engine([response])).create_plan("The goal", ["todos"])
        return [(s.description, s.dependencies) for s in plan.steps]

    def test_steps_given_as_plain_strings(self):
        assert self._parse('{"steps": ["Read the file", "Fix it"]}') == [
            ("Read the file", []), ("Fix it", [])]

    def test_null_steps_fall_back_to_the_goal(self):
        assert self._parse('{"steps": null}') == [("The goal", [])]

    @pytest.mark.parametrize("dependencies", [["step 1"], 1, "Step 1", [1, None]])
    def test_loosely_typed_dependencies_keep_the_plan(self, dependencies):
        second = dict(_step(2, "Fix"), dependencies=dependencies)
        assert self._parse(_plan(_step(1, "Read"), second)) == [("Read", []), ("Fix", [1])]

    def test_loosely_typed_step_numbers_keep_the_plan(self):
        first = dict(_step("Step 1", "Read"), dependencies=None)
        assert self._parse(_plan(first, _step("Step 2", "Fix", [1]))) == [
            ("Read", []), ("Fix", [1])]

    @pytest.mark.parametrize("wrap", ["{}", "```json\n{}\n```", "Here is the plan:\n{}\nDone."])
    def test_bare_array_of_steps(self, wrap):
        steps = json.dumps([_step(1, "Read"), _step(2, "Fix", [1])])
        assert self._parse(wrap.replace("{}", steps)) == [("Read", []), ("Fix", [1])]

    def test_step_without_description_is_not_sent_as_an_empty_message(self):
        engine = _engine([_plan(_step(1, "Read"), _step(2, " "), _step(3, "Fix")), "a", "b", "c"])
        _run(engine)
        assert engine.client.prompts()[1:] == ["Read", "Fix"]


class TestStepOrder:
    def test_step_listed_before_its_dependency_runs_after_it(self):
        engine = _engine(
            [_plan(_step(2, "Deploy", [1]), _step(1, "Build"), _step(3, "Announce", [2])),
             "a", "b", "c"])
        output, executor = _run(engine)
        assert engine.client.prompts()[1:] == ["Build", "Deploy", "Announce"]
        assert [s.dependencies for s in executor.planner.plans[-1].steps] == [[], [1], [2]]
        assert "2. Deploy (deps: [1])" in output


class TestManualActions:
    def test_pending_manual_action_is_listed_instead_of_success(self):
        command = "Run manually: python tools/SnippetManager/snippet_manager.py delete 7"
        engine = _engine(
            [_plan(_step(1, "Delete snippet 7", tool="snippets"), _step(2, "Say bye")),
             [("snippets", {})], "I asked for the deletion.", "Bye."],
            tools={"snippets": lambda arguments: _result(
                ToolStatus.MANUAL_REQUIRED, stdout=command)},
        )
        output, _ = _run(engine)
        assert "Bye." in output
        assert f"Step 1: {command}" in output
        assert "completed successfully" not in output

    def test_manual_action_is_listed_when_a_later_step_fails(self):
        engine = _engine(
            [_plan(_step(1, "Delete snippet 7", tool="snippets"), _step(2, "Say bye")),
             [("snippets", {})], "I asked for the deletion.", RuntimeError("network down")],
            tools={"snippets": lambda arguments: _result(
                ToolStatus.MANUAL_REQUIRED, stdout="Run manually: delete 7")},
        )
        output, _ = _run(engine)
        assert "Execution failed at step 2" in output
        assert "Step 1: Run manually: delete 7" in output

    def test_manual_action_survives_next_to_a_retried_call(self):
        replies = [_result(ToolStatus.TIMEOUT, error_message="timed out"), _result(stdout="ok")]
        engine = _engine(
            [_plan(_step(1, "Tidy up")), [("list", {})], [("list", {}), ("snippets", {})], "Ok."],
            tools={"list": lambda arguments: replies.pop(0),
                   "snippets": lambda arguments: _result(
                       ToolStatus.MANUAL_REQUIRED, stdout="Run manually: delete 7")},
        )
        output, _ = _run(engine)
        assert "Step 1: Run manually: delete 7" in output
        assert "timed out" in output
        assert "All steps completed" not in output


class TestConfiguredModel:
    def test_planning_and_steps_both_use_the_agent_model(self):
        engine = _engine([_plan(_step(1, "Work")), "ok"], model_name="gpt-4o-mini")
        _run(engine, model="o3-mini")
        assert [r["model"] for r in engine.client.requests] == ["o3-mini", "o3-mini"]


class TestTraceToolOutputs:
    def test_trace_shows_no_output_for_a_tool_that_never_ran(self):
        engine = _engine(
            [_plan(_step(1, "Count TODOs", tool="todos")), "I guess 3"],
            tools={"todos": lambda arguments: _result(stdout="17")},
        )
        _, executor = _run(engine)
        assert "todos" not in executor.get_reasoning_trace(include_metadata=True)

    def test_trace_shows_every_result_the_tools_returned(self):
        def todos(arguments):
            if arguments["path"] == "wrong":
                return _result(ToolStatus.ERROR, error_message="bad path")
            return _result(stdout="17 found")

        engine = _engine(
            [_plan(_step(1, "Count TODOs")), [("todos", {"path": "wrong"})],
             [("todos", {"path": "right"})], "There are some TODOs.", "DONE"],
            tools={"todos": todos},
        )
        _, executor = _run(engine)
        trace = executor.get_reasoning_trace(include_metadata=True)
        assert "bad path" in trace
        assert "17 found" in trace

    def test_cli_shows_tool_output_with_brackets_literally(self, tmp_path, monkeypatch):
        # Rich reads [..] as markup: "[/b]" raised out of the display and ended
        # the chat, "[red]" vanished.
        diff = "- hello\n+ [red]hello[/red] [/b] C:\\\\[dir]"
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        cli = ChatCLI(settings=Settings(
            openai_api_key="task-agents-test-key", stream_responses=False,
            history_file=str(tmp_path / "history.json")))
        cli.console = Console(file=io.StringIO(), width=200)
        cli.chat_engine.client = _ScriptedClient(
            [_plan(_step(1, "Compare")), [("compare_files", {})], "They differ."])
        cli.chat_engine.tool_executor = lambda name, arguments: _result(stdout=diff)
        cli.agent.execute_task("compare all files", use_planning=True)

        cli.handle_command("/show_reasoning")
        shown = cli.console.file.getvalue()
        assert json.dumps(diff) in shown
        assert "Error retrieving" not in shown

    def test_cli_survives_brackets_in_a_trace_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        cli = ChatCLI(settings=Settings(
            openai_api_key="task-agents-test-key", history_file=str(tmp_path / "history.json")))
        cli.console = Console(file=io.StringIO(), width=200)

        class _BrokenAgent:
            def get_reasoning_trace(self, include_metadata):
                raise ValueError("bad tag [/b]")

        cli.agent = _BrokenAgent()
        cli.display_reasoning_trace()
        assert "bad tag [/b]" in cli.console.file.getvalue()


class TestQuestionsAreNotPlanned:
    @pytest.mark.parametrize("message", [
        "What is the first law of thermodynamics?",
        "how do I exit vim after saving",
        "Is Python faster than Ruby at all?",
        "find android phones under 200 dollars",
    ])
    def test_simple_message_takes_one_request(self, message):
        engine = _engine(["The answer."])
        assert AgentExecutor(chat_engine=engine).execute_task(message) == "The answer."

    def test_work_requests_are_still_planned(self):
        executor = AgentExecutor(chat_engine=_engine([]))
        assert not executor._needs_planning("which file is the first?")
        for message in (
            "Rename all files in src",
            "Is the build broken? Fix all the errors",
            "What changed today, and then write a summary",
            "When you are done, email all users",
        ):
            assert executor._needs_planning(message), message
