#!/usr/bin/env python3
"""
AgentExecutor - Execute complex multi-step tasks

Version 1.2: Planner-backed execution with reasoning traces
"""

import json
import re
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple
from ChatSystem.core.chat_engine import ChatEngine
from ChatSystem.core.config import Settings
from ..persona import persona_message
from .planner import TaskPlanner, TaskPlan, TaskStep
from .reasoner import Reasoner


class _ToolCall(NamedTuple):
    """One finished tool call of a turn, as recorded in the conversation."""

    round: int  # Calls issued by the same assistant message share a round.
    name: str
    arguments: str
    succeeded: bool
    error: Optional[str]

    def describe_failure(self) -> str:
        return f"{self.name}({self.arguments}) failed: {self.error}"


class _UnfinishedTask(NamedTuple):
    """What `retry` runs, and the point in the conversation it belongs to."""

    resume: Callable[[], str]
    messages: List
    last_message: Any  # None if the conversation was still empty.


class AgentExecutor:
    """
    Executes complex, multi-step tasks by breaking them down into a plan and
    leveraging tool execution with introspectable reasoning.

    Version 1.2 Features:
    - LLM-backed plan generation
    - Step-by-step execution with status tracking
    - Reasoning trace export
    - Graceful failure handling with context

    Attributes:
        chat_engine (ChatEngine): The chat engine used for interacting with the LLM.
        settings (Optional[Settings]): The application settings.
        max_iterations (int): The maximum number of iterations for the agent.
        enable_planning (bool): Whether to use planning for multi-step tasks.
        planner (TaskPlanner): An instance of the task planner.
        reasoner (Reasoner): An instance of the reasoner to track the agent's
            thought process.
    """

    # A message consisting only of one of these resumes an unfinished task.
    RESUME_COMMANDS = ("resume", "retry")

    SYSTEM_PERSONA = """You are a task execution agent with access to powerful utilities.

Your capabilities:
- Break down complex tasks into step-by-step plans
- Execute tasks systematically using available tools
- Track reasoning and provide transparent execution traces
- Handle failures gracefully and provide clear context

Available tools: {tools}

When executing tasks:
1. Understand the goal clearly
2. Create a detailed plan if the task is complex
3. Execute each step carefully
4. Track progress and handle errors
5. Provide clear results with reasoning"""

    def __init__(
        self,
        chat_engine: ChatEngine,
        settings: Optional[Settings] = None,
        max_iterations: int = 5,
        enable_planning: bool = True,
        model: Optional[str] = None,
    ):
        """
        Initializes the AgentExecutor.

        Args:
            chat_engine (ChatEngine): The chat engine for LLM interactions.
            settings (Optional[Settings], optional): Application settings.
                Defaults to None.
            max_iterations (int, optional): The maximum number of iterations.
                Defaults to 5.
            enable_planning (bool, optional): Whether to enable planning.
                Defaults to True.
        """
        self.chat_engine = chat_engine
        self.settings = settings
        self.max_iterations = max_iterations
        self.enable_planning = enable_planning
        self.model = model

        self.planner = TaskPlanner(chat_engine=chat_engine)
        self.reasoner = Reasoner()

        # Add system persona to conversation (idempotent — the conversation may
        # have reloaded a history that already contains it)
        self.chat_engine.conversation.ensure_system_message(
            persona_message("task_executor", self.get_formatted_persona()))

    def get_formatted_persona(self) -> str:
        """The persona with the live tool list substituted into `{tools}`.

        Used both at construction and when AgentManager re-injects the persona
        after an engine swap, so both paths produce an identical system prompt.
        """
        tool_names = [tool.get("function", {}).get("name", "unknown")
                      for tool in self.chat_engine.tools] if self.chat_engine.tools else []
        return self.SYSTEM_PERSONA.format(tools=", ".join(tool_names))

    @property
    def chat_engine(self) -> ChatEngine:
        return self._chat_engine

    @chat_engine.setter
    def chat_engine(self, engine: ChatEngine) -> None:
        # The planner holds its own engine reference; keep it in sync so that
        # AgentManager swapping a cached executor's engine (on /agent switch)
        # doesn't leave the planner generating plans against a stale engine.
        self._chat_engine = engine
        # An unfinished task relies on the results in its own conversation, so
        # it must not be resumed in another session's.
        self._unfinished: Optional[_UnfinishedTask] = None
        planner = getattr(self, "planner", None)
        if planner is not None:
            planner.chat_engine = engine

    def execute_task(self, user_request: str, use_planning: Optional[bool] = None) -> str:
        """
        Executes a given task.

        This method serves as the main entry point for the agent. It assesses the
        user's request, decides whether to use a single or multi-step approach,
        and returns the final result. After a task stopped early, the request
        "resume" or "retry" continues it instead (see `resume_task`).

        Args:
            user_request (str): The user's request or task description.
            use_planning (Optional[bool]): Override for planning decision.
                If None, uses heuristics.

        Returns:
            str: The final result or response from the agent.
        """

        if (
            use_planning is None
            and self._can_resume()
            and user_request.strip().lower() in self.RESUME_COMMANDS
        ):
            return self.resume_task()
        return self._start_task(user_request, use_planning)

    def _start_task(self, user_request: str, use_planning: Optional[bool]) -> str:
        """Run a request that is not a resume command. See `execute_task`."""
        # `retry` must never fall back to an older task than the last one that
        # failed, so that one is put aside until this request went well.
        earlier = self._unfinished if self._can_resume() else None
        self._unfinished = None

        # Clear previous reasoning
        self.reasoner.clear()

        # Step 1: Understand the task
        self.reasoner.add_thought(f"User wants: {user_request}")

        # Step 2: Determine if planning is needed
        if use_planning is None:
            is_multi_step = self.enable_planning and self._needs_planning(user_request)
        else:
            is_multi_step = use_planning

        if is_multi_step:
            self.reasoner.add_action("Creating multi-step plan")
            return self._execute_multi_step(user_request)

        self.reasoner.add_action("Executing single-step task")
        conversation = self.chat_engine.conversation
        prior_ids = {id(m) for m in conversation.messages}
        with self._restart_on_retry(user_request, use_planning=False):
            response = self._execute_single_step(user_request)
        new_messages = [m for m in conversation.messages if id(m) not in prior_ids]
        tools_ran = any(m.role == "tool" for m in new_messages)
        if (
            self._detect_turn_failure(response, tools_ran)[0] is None
            and not self._sort_tool_failures(new_messages)[0]
        ):
            self._unfinished = earlier
        return response

    def resume_task(self) -> str:
        """
        Continues the last task that stopped early.

        A plan continues at the step that failed or was interrupted; finished
        steps keep their results and are not run again. A request that failed
        before there was a plan is started again.

        Returns:
            str: The result of the resumed task (for a plan: its progress and
            the steps run now), or a note that there is nothing to resume.
        """
        unfinished = self._unfinished if self._can_resume() else None
        self._unfinished = None
        if unfinished is None:
            return "Nothing to resume: the last task finished or none was started."
        return unfinished.resume()

    def _keep_unfinished(self, resume: Callable[[], str]) -> None:
        """Remember how to resume the current task from this point."""
        messages = self.chat_engine.conversation.messages
        last_message = next((m for m in reversed(messages) if m.role != "system"), None)
        self._unfinished = _UnfinishedTask(resume, messages, last_message)

    def _can_resume(self) -> bool:
        """
        Whether there is an unfinished task whose conversation still exists.

        Clearing the history removes the results a plan builds on, and nobody
        who cleared the chat expects an old task to run.
        """
        if self._unfinished is None:
            return False
        messages = self.chat_engine.conversation.messages
        if self._unfinished.last_message is None:
            # Clearing starts a new list, also when there was nothing in it.
            return messages is self._unfinished.messages
        return any(m is self._unfinished.last_message for m in messages)

    @contextmanager
    def _restart_on_retry(self, user_request: str, use_planning: bool) -> Iterator[None]:
        """Make `retry` start the request again if the block raises (or Ctrl+C)."""
        try:
            yield
        except BaseException:
            self._keep_unfinished(lambda: self._start_task(user_request, use_planning))
            raise

    def _resume_plan(self, plan: TaskPlan) -> str:
        """Run the steps of a stopped plan that did not finish."""
        self.reasoner.clear()
        self.reasoner.add_thought(f"User wants to resume: {plan.goal}")
        self.reasoner.add_action("Resuming unfinished plan")

        for step in plan.steps:
            if step.status in ("failed", "running"):
                step.status = "pending"
                step.error_message = None
                step.outputs = None
            elif step.outputs:
                # Was reported when the step ran.
                step.outputs.pop("recovered_failures", None)

        return self._run_plan(plan)

    def _needs_planning(self, request: str) -> bool:
        """
        Determines if a task requires planning using a simple heuristic.

        This method checks for keywords that typically indicate a multi-step
        process.

        Args:
            request (str): The user's request.

        Returns:
            bool: True if planning is likely needed, otherwise False.
        """
        # Match on word boundaries so 'all' doesn't fire on 'install'/'call',
        # nor 'find and' on 'find android', etc.
        multi_step_phrases = ["and then", "analyze and", "find and", "create and"]
        multi_step_words = [
            "after", "first", "second", "finally", "multiple", "all", "each", "every",
        ]

        request_lower = request.lower()
        if any(re.search(rf"\b{phrase}\b", request_lower) for phrase in multi_step_phrases):
            return True
        # In a lone question these words describe the subject ("the first law"),
        # not a sequence of work. Tools stay available without a plan.
        if self._is_single_question(request_lower):
            return False
        return any(re.search(rf"\b{word}\b", request_lower) for word in multi_step_words)

    @staticmethod
    def _is_single_question(request: str) -> bool:
        """Whether a lower-cased request is one question and nothing else."""
        request = request.strip()
        if re.search(r"[.?!;]\s|\n", request):
            return False  # More than one sentence: may go on to ask for work.
        if re.match(r"(?:what|why|who|where|which|how)\b", request):
            return True
        return request.endswith("?") and bool(
            re.match(r"(?:when|is|are|was|were|do|does|did|has|have)\b", request)
        )

    def _execute_single_step(self, request: str) -> str:
        """
        Executes a simple, single-step task.

        This method directly passes the request to the chat engine to handle.

        Args:
            request (str): The user's request.

        Returns:
            str: The response from the chat engine.
        """

        self.reasoner.add_thought("Executing as single-step task")

        # Use chat engine to handle the request
        response_parts = []

        for chunk in self.chat_engine.chat(request, model=self.model):
            response_parts.append(chunk)

        response = "".join(response_parts)
        self.reasoner.add_observation(f"Completed: {response[:100]}...")

        return response

    def _execute_multi_step(self, request: str) -> str:
        """
        Executes a multi-step task using structured planning and execution.

        Version 1.2: Creates a TaskPlan, executes each step with ToolExecutor,
        updates statuses, handles failures, and provides reasoning traces.

        Args:
            request (str): The user's request.

        Returns:
            str: The consolidated result of the multi-step execution.
        """

        # Get available tools
        available_tools = [
            tool.get("function", {}).get("name", "unknown")
            for tool in self.chat_engine.tools
        ] if self.chat_engine.tools else []

        # Step 1: Create plan
        self.reasoner.add_thought("Creating structured plan")
        with self._restart_on_retry(request, use_planning=True):
            plan = self.planner.create_plan(request, available_tools, model=self.model)

        self.reasoner.add_observation(f"Created plan with {len(plan.steps)} steps")

        # Step 2: Execute plan step by step
        return self._run_plan(plan)

    def _run_plan(self, plan: TaskPlan) -> str:
        """
        Runs a plan's pending steps in order, stopping at the first failure.

        Args:
            plan (TaskPlan): A new plan, or an unfinished one being resumed.

        Returns:
            str: The plan followed by the result of every step run.
        """
        try:
            return self._run_steps(plan)
        finally:
            # Also when an interruption (Ctrl+C in the CLI) unwinds this method.
            if plan.status != "done":
                self._keep_unfinished(lambda: self._resume_plan(plan))

    def _run_steps(self, plan: TaskPlan) -> str:
        """The body of `_run_plan`."""
        results = [self.planner.get_plan_summary(plan), "", "🚀 Execution:", ""]

        plan.status = "running"
        iteration = 0

        # Budget = one pass per step plus max_iterations worth of retries, so a
        # linear N-step plan always has room to finish. max_iterations alone
        # (default 5) would falsely fail any plan with more than 5 steps.
        step_budget = len(plan.steps) + self.max_iterations

        while not self.planner.is_plan_complete(plan) and iteration < step_budget:
            iteration += 1

            # Get next step
            next_step = self.planner.get_next_step(plan)
            if not next_step:
                # Check if we failed
                if self.planner.has_failed_steps(plan):
                    break
                # No more steps available
                break

            # Execute step
            self.reasoner.add_thought(f"Executing step {next_step.step_number}: {next_step.description}")

            step_result = self._execute_step(plan, next_step)
            results.append(step_result)

            # Check for failure
            if next_step.status == "failed":
                results.append(f"\n❌ Execution failed at step {next_step.step_number}")
                results.append(f"Error: {next_step.error_message}")
                results.append(f"\nContext: {next_step.description}")
                not_run = [s for s in plan.steps if s.status == "pending"]
                if not_run:
                    results.append(f"\n⏭️  Not run ({len(not_run)}):")
                    results.extend(f"- Step {s.step_number}: {s.description}" for s in not_run)
                results.append(
                    f"\nSay `retry` to continue from step {next_step.step_number}; "
                    "finished steps are not run again."
                )
                plan.status = "failed"
                break

        manual_actions = [
            (step.step_number, action)
            for step in plan.steps
            for action in (step.outputs or {}).get("manual_actions", [])
        ]

        # Check final status
        if self.planner.is_plan_complete(plan):
            plan.status = "done"
            recovered = sum(
                len((step.outputs or {}).get("recovered_failures", [])) for step in plan.steps
            )
            if manual_actions:
                pass  # Not a success yet; listed below.
            elif recovered:
                results.append(
                    f"\n✅ All steps completed. {recovered} tool call(s) failed on the way "
                    "and were retried, see ⚠️  above."
                )
            else:
                results.append("\n✅ All steps completed successfully!")
        elif self.planner.has_failed_steps(plan):
            # Failure was already reported inline; ensure status reflects it.
            plan.status = "failed"
        elif iteration >= step_budget:
            results.append(f"\n⚠️  Step budget ({step_budget}) reached before completion")
            plan.status = "failed"
        else:
            # No runnable step remains but the plan isn't complete: remaining
            # steps have unsatisfiable/cyclic dependencies. Surface it instead of
            # exiting silently and dropping those steps.
            stalled = [s for s in plan.steps if s.status == "pending"]
            results.append(
                f"\n⚠️  Stalled: {len(stalled)} step(s) could not run due to unmet dependencies"
            )
            plan.status = "failed"

        # Also after a failure: the steps before it may have left some.
        if manual_actions:
            results.append(f"\n⚠️  Not finished: {len(manual_actions)} action(s) need you:")
            results.extend(f"- Step {n}: {action}" for n, action in manual_actions)

        # Attach reasoning trace to conversation
        self.reasoner.attach_to_conversation(self.chat_engine.conversation)

        return "\n".join(results)

    def _execute_step(self, plan: TaskPlan, step: TaskStep) -> str:
        """
        Execute a single step in the plan.

        The chat engine runs any tool calls internally, so a tool failure is not
        visible from its returned text. We therefore inspect the ``tool``-role
        messages the engine appended during this turn and mark the step
        ``failed`` (not ``done``) when a tool actually ran and errored. Without
        this, a step is marked complete even though its tool blew up. A turn that
        ended without an answer (see ``_detect_turn_failure``) fails the step too.

        Args:
            plan: The TaskPlan containing this step
            step: The TaskStep to execute

        Returns:
            Formatted string with step execution result
        """
        # Update status to running
        self.planner.update_step_status(plan, step.step_number, "running")
        self.reasoner.add_action(f"Running step {step.step_number}")

        result_lines = [f"▶️  Step {step.step_number}: {step.description}"]

        try:
            # Tool steps get an explicit "execute step N" framing; plain steps
            # use the description directly. Either way the engine may call tools.
            prompt = (
                f"Execute step {step.step_number}: {step.description}"
                if step.tool_needed
                else step.description
            )

            # Snapshot existing messages by identity so we can find the tool
            # messages added by THIS turn even if auto-summarize reorders the
            # list (current-turn messages survive as the same objects).
            convo = self.chat_engine.conversation
            prior_ids = {id(m) for m in convo.messages}

            response_parts = []
            for chunk in self.chat_engine.chat(prompt, model=self.model):
                response_parts.append(chunk)
            result = "".join(response_parts)

            new_messages = [m for m in convo.messages if id(m) not in prior_ids]
            new_tool_messages = [m for m in new_messages if m.role == "tool"]
            turn_error, partial_answer = self._detect_turn_failure(
                result, bool(new_tool_messages))

            # Trace what the tools returned, not the model's account of it.
            payloads = [self._parse_tool_payload(m) for m in new_tool_messages]
            for message, payload in zip(new_tool_messages, payloads):
                self.reasoner.add_tool_output(
                    message.name or "unknown", payload or message.content)
            manual_actions = [
                str(p.get("error") or "manual action required")
                for p in payloads if p.get("requires_manual_action")
            ]
            if manual_actions:
                step.outputs = {"manual_actions": manual_actions}

            unresolved, retried, corrected = self._sort_tool_failures(new_messages)
            if (
                corrected and not unresolved and not turn_error
                and not self._confirm_step_done(step, corrected)
            ):
                unresolved = corrected
            tool_error = unresolved[0].error if unresolved else None

            if tool_error:
                self.planner.update_step_status(
                    plan, step.step_number, "failed", error_message=tool_error
                )
                result_lines.append(f"   ✗ Tool failed: {tool_error[:200]}")
                self.reasoner.add_observation(
                    f"Step {step.step_number} tool failed: {tool_error}"
                )
            elif turn_error:
                self.planner.update_step_status(
                    plan, step.step_number, "failed", error_message=turn_error
                )
                result_lines.append(f"   ✗ {turn_error}")
                if partial_answer:
                    result_lines.extend(["", partial_answer, ""])
                self.reasoner.add_observation(
                    f"Step {step.step_number} failed: {turn_error}"
                )
            else:
                self.planner.update_step_status(
                    plan, step.step_number, "done", result=result
                )
                # This string is all the caller gets back, so the answer must be
                # whole. Multi-line answers get their own block: a list, table or
                # code fence glued to the check mark would not render as Markdown.
                answer = result.strip() or "(tools ran; the model added no comment)"
                if "\n" in answer:
                    result_lines.extend(["   ✓ Done", "", answer, ""])
                else:
                    result_lines.append(f"   ✓ {answer}")
                if retried or corrected:
                    recovered = [call.describe_failure() for call in retried + corrected]
                    step.outputs = {**(step.outputs or {}), "recovered_failures": recovered}
                    result_lines.extend(
                        f"   ⚠️  {failure[:300]} (then retried)" for failure in recovered
                    )
                self.reasoner.add_observation(f"Step {step.step_number} completed")

        except Exception as e:
            error_msg = str(e)
            self.planner.update_step_status(
                plan,
                step.step_number,
                "failed",
                error_message=error_msg
            )

            result_lines.append(f"   ✗ Error: {error_msg}")
            self.reasoner.add_observation(f"Step {step.step_number} failed: {error_msg}")

        return "\n".join(result_lines)

    @staticmethod
    def _parse_tool_payload(message) -> Dict[str, Any]:
        """The JSON object stored in a ``tool`` message, or {} if it isn't one."""
        try:
            data = json.loads(message.content or "")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _detect_turn_failure(result: str, tools_ran: bool) -> Tuple[Optional[str], str]:
        """
        Detect a turn that ended without a complete answer.

        The chat engine reports its own aborts, and replies the API cut short,
        as plain text at the end of the response.

        Args:
            result: The full response text of the turn.
            tools_ran: Whether any tool ran; an action without a comment is fine.

        Returns:
            The reason (None if the turn is usable) and the text before it.
        """
        # The fixed messages of ChatEngine._handle_tool_calls and _ending_notice.
        aborted = re.search(
            r"(?:^|\n)(?:Error: (Maximum tool call depth \(\d+\) exceeded\."
            r"|Tool executor not configured)"
            r"|\[(No reply: the model used all \d+ tokens [^\n]*"
            r"|Reply cut off at the \d+-token limit[^\n]*"
            r"|Reply stopped by the API's content filter\.)\])\s*$",
            result,
        )
        if aborted:
            return aborted.group(1) or aborted.group(2), result[:aborted.start()].strip()
        if not result.strip() and not tools_ran:
            return "The model returned an empty response", ""
        return None, result

    @classmethod
    def _sort_tool_failures(
        cls, turn_messages: List
    ) -> Tuple[List[_ToolCall], List[_ToolCall], List[_ToolCall]]:
        """
        Sort the failed tool calls of a turn by whether the model made up for them.

        The engine lets the model call tools again after seeing their results, so
        it can repeat a call or fix its arguments. Each success can make up for
        one failure of the same tool from an EARLIER round of the turn; calls
        within one round were issued together, so none is a retry of another.

        Args:
            turn_messages: Every message added during the turn, in order.

        Returns:
            Three lists: failures nothing made up for; failures whose very same
            call succeeded later; and failures followed by a success with OTHER
            arguments. The last may be a corrected call ("wrong path, right
            path") or unrelated work ("file a, then file b"), which the calls
            alone cannot tell apart.
        """
        calls: List[_ToolCall] = []
        arguments_by_id: Dict[Any, str] = {}
        round_number = 0
        for msg in turn_messages:
            if msg.role == "assistant" and msg.tool_calls:
                round_number += 1
                arguments_by_id = {
                    call.get("id"): cls._normalize_arguments(call) for call in msg.tool_calls
                }
            elif msg.role == "tool":
                calls.append(_ToolCall(
                    round=round_number,
                    name=msg.name or "tool",
                    arguments=arguments_by_id.get(msg.tool_call_id, ""),
                    succeeded=cls._parse_tool_payload(msg).get("success") is True,
                    error=cls._detect_tool_failure([msg]),
                ))

        unresolved = [call for call in calls if call.error is not None]
        successes = [call for call in calls if call.succeeded]
        retried: List[_ToolCall] = []
        corrected: List[_ToolCall] = []
        # Exact repeats first, so that a success is not spent on another failure.
        for same_arguments, made_up_for in ((True, retried), (False, corrected)):
            for failure in list(unresolved):
                success = next(
                    (s for s in successes
                     if s.name == failure.name and s.round > failure.round
                     and (not same_arguments or s.arguments == failure.arguments)),
                    None,
                )
                if success is not None:
                    successes.remove(success)
                    unresolved.remove(failure)
                    made_up_for.append(failure)
        return unresolved, retried, corrected

    @staticmethod
    def _normalize_arguments(tool_call: Dict[str, Any]) -> str:
        """A tool call's arguments as text that is equal for equal arguments."""
        arguments = (tool_call.get("function") or {}).get("arguments") or ""
        try:
            return json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False)
        except ValueError:
            return arguments

    def _confirm_step_done(self, step: TaskStep, failures: List[_ToolCall]) -> bool:
        """
        Ask the model whether a step is complete despite failed tool calls.

        Later steps may act on the result (e.g. delete the originals after a
        conversion), so any reply but a plain DONE counts as not done.

        Args:
            step: The step whose turn just ended.
            failures: Failed calls that a later, different call may have replaced.

        Returns:
            True only if the model answered DONE.
        """
        failed = "\n".join(f"- {call.describe_failure()}" for call in failures)
        # Nothing may run while checking, so the tools are detached.
        attached_tools = self.chat_engine.tools
        self.chat_engine.tools = []
        try:
            reply = "".join(self.chat_engine.chat(
                f"Check step {step.step_number} ({step.description}) before moving on. "
                f"These tool calls failed:\n{failed}\n\n"
                "Later calls of the same tool succeeded with different arguments. Reply with "
                "only DONE if those replaced the failed calls and nothing the step asked for "
                "is missing. Otherwise reply INCOMPLETE and say what is missing.",
                model=self.model,
            ))
        finally:
            self.chat_engine.tools = attached_tools
        return reply.strip().strip("*`\"'.").upper() == "DONE"

    @staticmethod
    def _detect_tool_failure(tool_messages: List) -> Optional[str]:
        """
        Return the first tool error among ``tool``-role messages, else None.

        Tool results are persisted as JSON (``ToolExecutionResult.to_legacy_dict``
        or a bare ``{"error": ...}`` envelope). A genuine failure is
        ``success`` is False or an ``error`` key with no success flag.
        ``manual_required`` is deliberately NOT a failure — it is a
        deferred-action signal the caller is meant to act on (see CLAUDE.md), so
        it is skipped.

        This is fail-closed: if any of these messages is an error, the step is
        treated as failed even if another tool succeeded. A step-execution engine
        should not report success when a tool it called blew up. Whether the
        model made up for a failure later in the turn is decided by
        ``_sort_tool_failures``.

        Args:
            tool_messages: Conversation ``Message`` objects with ``role == 'tool'``.

        Returns:
            The error string of the first failed tool message, or None.
        """
        for msg in tool_messages:
            if not msg.content:
                continue
            try:
                data = json.loads(msg.content)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("requires_manual_action"):
                continue  # manual_required is a deferred action, not a failure
            if data.get("success") is False or ("error" in data and "success" not in data):
                return str(data.get("error", "tool execution failed"))
        return None

    def get_reasoning_trace(self, include_metadata: bool = False) -> str:
        """
        Retrieves the reasoning trace for the last executed task.

        Args:
            include_metadata: Whether to include tool outputs and metadata

        Returns:
            str: A string detailing the agent's thought process.
        """
        return self.reasoner.get_reasoning_trace(include_metadata=include_metadata)

    def export_reasoning_trace(self) -> dict:
        """
        Export reasoning trace as dictionary.

        Returns:
            Dictionary representation of reasoning trace
        """
        return self.reasoner.export_trace_dict()
