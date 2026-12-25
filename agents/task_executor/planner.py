#!/usr/bin/env python3
"""
TaskPlanner - Break down complex tasks into steps

Version 1.2: Enhanced with LLM-backed planning and rich step tracking
"""

import re
import json
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field
from ChatSystem.core.chat_engine import ChatEngine


class TaskStep(BaseModel):
    """
    Represents a single step in a task plan.

    Attributes:
        step_number: Sequential step number
        description: Human-readable description of what this step does
        tool_needed: Name of the tool to execute (if any)
        dependencies: List of step numbers that must complete before this step
        status: Current execution status (pending/running/done/failed/skipped)
        inputs: Input data for this step (from dependencies or user)
        outputs: Output data produced by this step
        result: Execution result from ToolExecutionResult
        error_message: Error message if step failed
    """

    step_number: int
    description: str
    tool_needed: Optional[str] = None
    dependencies: List[int] = Field(default_factory=list)
    status: str = "pending"  # pending, running, done, failed, skipped
    inputs: Optional[Dict[str, Any]] = None
    outputs: Optional[Dict[str, Any]] = None
    result: Optional[Any] = None
    error_message: Optional[str] = None


class TaskPlan(BaseModel):
    """
    Represents a complete task plan.

    Attributes:
        goal: The high-level goal this plan achieves
        steps: List of TaskStep objects to execute
        current_step: Current step number being executed
        status: Overall plan status (pending/running/done/failed)
        metadata: Additional metadata about the plan
    """

    goal: str
    steps: List[TaskStep]
    current_step: int = 0
    status: str = "pending"  # pending, running, done, failed
    metadata: Dict[str, Any] = Field(default_factory=dict)


class TaskPlanner:
    """
    Plans multi-step tasks using LLM intelligence.

    Version 1.2: Uses single LLM call to generate structured plans
    with numbered steps, required tools, and dependencies.
    """

    PLANNING_PROMPT = """You are a task planning expert. Break down the following goal into a detailed execution plan.

Goal: {goal}

Available tools:
{available_tools}

Create a numbered plan with the following for each step:
1. Clear description of what needs to be done
2. Which tool to use (if any) - must be from the available tools list
3. Dependencies on previous steps (by step number)

Format your response as a JSON object with this structure:
{{
  "steps": [
    {{
      "step_number": 1,
      "description": "Clear description",
      "tool_needed": "tool_name or null",
      "dependencies": []
    }},
    ...
  ]
}}

Important:
- Be specific and actionable in step descriptions
- Only use tools from the available tools list
- Dependencies should reference step numbers that must complete first
- Keep steps atomic - one clear action per step
- If no tool is needed, set tool_needed to null
"""

    def __init__(self, chat_engine: Optional[ChatEngine] = None):
        """
        Initialize the TaskPlanner.

        Args:
            chat_engine: Optional ChatEngine for LLM-backed planning
        """
        self.plans: List[TaskPlan] = []
        self.chat_engine = chat_engine

    def create_plan(
        self,
        goal: str,
        available_tools: List[str],
        model: Optional[str] = None,
    ) -> TaskPlan:
        """
        Create a task plan based on the goal using LLM intelligence.

        This method makes a single LLM call to generate a structured plan
        with numbered steps, required tools, and dependencies.

        Args:
            goal: The high-level task goal
            available_tools: List of available tool names
            model: Model for the planning call. None uses the engine's default.

        Returns:
            TaskPlan object with structured steps
        """

        # If no chat engine, create a simple heuristic plan
        if not self.chat_engine:
            return self._create_simple_plan(goal, available_tools)

        # Format the planning prompt
        tools_list = "\n".join([f"- {tool}" for tool in available_tools])
        prompt = self.PLANNING_PROMPT.format(
            goal=goal,
            available_tools=tools_list
        )

        # Get plan from LLM. The prompt names the tools, but they are detached
        # for this one call: with them attached the model can call them, running
        # side effects (possibly twice) before any plan exists.
        attached_tools = self.chat_engine.tools
        self.chat_engine.tools = []
        try:
            response = "".join(self.chat_engine.chat(prompt, model=model))
        finally:
            self.chat_engine.tools = attached_tools

        # Parse the JSON response
        steps = self._parse_plan_response(response, available_tools)
        steps = self._normalize_steps(steps)

        metadata = {
            "planning_method": "llm",
            "available_tools": available_tools,
            "raw_response": response
        }

        # Degenerate LLM output (refusal prose, {"steps": []}, unparseable
        # plan) must not produce a zero-step plan — the executor would report
        # success without executing anything. Fall back to a single step that
        # runs the goal verbatim and record the degradation in the metadata.
        if not steps:
            steps = [TaskStep(
                step_number=1,
                description=goal,
                tool_needed=None,
                dependencies=[],
                status="pending"
            )]
            metadata["fallback_reason"] = "empty_or_unparseable_plan"

        # Create TaskPlan
        plan = TaskPlan(
            goal=goal,
            steps=steps,
            metadata=metadata
        )

        self.plans.append(plan)
        return plan

    def _parse_plan_response(self, response: str, available_tools: List[str]) -> List[TaskStep]:
        """
        Parse LLM response into structured TaskStep objects.

        Args:
            response: Raw LLM response
            available_tools: List of valid tool names

        Returns:
            List of TaskStep objects
        """
        entries = self._extract_plan_entries(response)
        if entries is None:
            # Fallback: parse numbered list format
            return self._parse_numbered_list(response, available_tools)

        # Models are loose with the schema ("dependencies": null, "step 1", a
        # plain string per step...). Coerce each field on its own so one odd
        # value costs that value, not the entire plan.
        steps: List[TaskStep] = []
        for position, entry in enumerate(entries, start=1):
            if isinstance(entry, str):
                entry = {"description": entry}
            if not isinstance(entry, dict):
                continue

            description = entry.get("description")
            description = "" if description is None else str(description).strip()
            if not description:
                # Nothing to execute; it would be sent as an empty prompt.
                continue

            # Validate tool exists
            tool_needed = entry.get("tool_needed")
            if tool_needed not in available_tools:
                tool_needed = None

            step_number = self._to_step_number(entry.get("step_number"))
            steps.append(TaskStep(
                step_number=position if step_number is None else step_number,
                description=description,
                tool_needed=tool_needed,
                dependencies=self._to_dependencies(entry.get("dependencies")),
                status="pending"
            ))

        return steps

    @staticmethod
    def _extract_plan_entries(response: str) -> Optional[List[Any]]:
        """
        Find the raw list of steps in an LLM response.

        Accepts the requested `{"steps": [...]}` object as well as a bare
        `[...]` array of steps.

        Args:
            response: Raw LLM response

        Returns:
            The unvalidated step entries, or None if there is no JSON plan
        """
        # The whole response first, then a fenced ```json block (prose around
        # the plan can contain other braces that make the greedy regex span
        # non-JSON text), then the greedy matches.
        candidates = [response]
        fenced = re.search(r'```(?:json)?\s*([\[{].*?[\]}])\s*```', response, re.DOTALL)
        if fenced:
            candidates.append(fenced.group(1))
        array_match = re.search(r'\[\s*\{.*\}\s*\]', response, re.DOTALL)
        # Only a top-level array: not the one inside a {"steps": [...]} object.
        if array_match and array_match.start() < response.index('{'):
            candidates.append(array_match.group())
        json_match = re.search(r'\{.*\}', response, re.DOTALL)
        if json_match:
            candidates.append(json_match.group())

        for candidate in candidates:
            try:
                data = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            entries = data.get("steps") if isinstance(data, dict) else data
            if isinstance(entries, dict):  # {"steps": {"1": {...}, "2": {...}}}
                entries = list(entries.values())
            if isinstance(entries, list):
                return entries
        return None

    @staticmethod
    def _to_step_number(value: Any) -> Optional[int]:
        """Coerce an LLM-supplied step number (2, 2.0, "2", "Step 2"), else None."""
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            match = re.fullmatch(r'\D*(\d+)\D*', value)
            if match:
                return int(match.group(1))
        return None

    @classmethod
    def _to_dependencies(cls, value: Any) -> List[int]:
        """Coerce LLM-supplied dependencies (null, 1, "1, 2", ["step 1"]) to ints."""
        if isinstance(value, str):
            value = value.split(",")
        elif not isinstance(value, list):
            value = [value]
        numbers = [cls._to_step_number(item) for item in value]
        return [number for number in numbers if number is not None]

    def _normalize_steps(self, steps: List[TaskStep]) -> List[TaskStep]:
        """
        Make step numbering safe for execution.

        LLM-generated plans can contain duplicate / restarted step numbers and
        dependencies on non-existent (hallucinated) or cyclic step numbers. Left
        unfixed, these cause silent execution deadlocks (a step whose dependency
        never completes) or wrong-target status updates. This moves any step
        listed before its own dependencies to after them (otherwise keeping the
        listed order), renumbers steps sequentially (1..N, guaranteeing
        uniqueness) and rewrites each step's dependencies to reference only
        real, earlier steps (which also breaks cycles).

        Args:
            steps: Parsed steps, possibly with duplicate numbers or bad deps.

        Returns:
            The steps in execution order, with normalized step_number and
            dependencies.
        """
        if not steps:
            return steps

        # Map each original step_number to the index of its FIRST occurrence.
        first_index: Dict[int, int] = {}
        for i, step in enumerate(steps):
            first_index.setdefault(step.step_number, i)

        depends_on: List[List[int]] = []
        for i, step in enumerate(steps):
            targets: List[int] = []
            for dep in step.dependencies:
                target = first_index.get(dep)
                if target is not None and target != i and target not in targets:
                    targets.append(target)
            depends_on.append(targets)

        # Repeatedly take the first step whose dependencies are all placed. If
        # none qualifies the rest is cyclic: take the first and drop its
        # unplaced dependencies.
        new_number: Dict[int, int] = {}
        ordered: List[TaskStep] = []
        remaining = list(range(len(steps)))
        while remaining:
            i = next(
                (r for r in remaining if all(d in new_number for d in depends_on[r])),
                remaining[0],
            )
            remaining.remove(i)
            step = steps[i]
            step.dependencies = [new_number[d] for d in depends_on[i] if d in new_number]
            step.step_number = len(ordered) + 1
            new_number[i] = step.step_number
            ordered.append(step)

        return ordered

    def _parse_numbered_list(self, response: str, available_tools: List[str]) -> List[TaskStep]:
        """
        Parse a numbered list format plan.

        Args:
            response: Raw LLM response with numbered list
            available_tools: List of valid tool names

        Returns:
            List of TaskStep objects
        """
        steps = []
        lines = response.split('\n')

        for line in lines:
            # Match numbered items: "1. Description" or "1) Description"
            match = re.match(r'^(\d+)[\.\)]\s+(.+)', line.strip())
            if match:
                step_num = int(match.group(1))
                description = match.group(2)

                # Try to detect tool mentions in description
                tool_needed = None
                for tool in available_tools:
                    if tool.lower() in description.lower():
                        tool_needed = tool
                        break

                step = TaskStep(
                    step_number=step_num,
                    description=description,
                    tool_needed=tool_needed,
                    dependencies=[],
                    status="pending"
                )
                steps.append(step)

        return steps

    def _create_simple_plan(self, goal: str, available_tools: List[str]) -> TaskPlan:
        """
        Create a simple single-step plan when no LLM is available.

        Args:
            goal: The task goal
            available_tools: List of available tools

        Returns:
            TaskPlan with a single step
        """
        step = TaskStep(
            step_number=1,
            description=goal,
            tool_needed=None,
            dependencies=[],
            status="pending"
        )

        plan = TaskPlan(
            goal=goal,
            steps=[step],
            metadata={"planning_method": "simple"}
        )

        self.plans.append(plan)
        return plan

    def update_step_status(
        self,
        plan: TaskPlan,
        step_number: int,
        status: str,
        result: Optional[Any] = None,
        error_message: Optional[str] = None
    ):
        """
        Update the status of a step.

        Args:
            plan: The TaskPlan containing the step
            step_number: Step number to update
            status: New status (pending/running/done/failed/skipped)
            result: Optional execution result
            error_message: Optional error message if failed
        """
        for step in plan.steps:
            if step.step_number == step_number:
                step.status = status
                if result is not None:
                    step.result = result
                if error_message is not None:
                    step.error_message = error_message
                break

    def get_next_step(self, plan: TaskPlan) -> Optional[TaskStep]:
        """
        Get the next step to execute based on dependencies.

        Args:
            plan: The TaskPlan to get next step from

        Returns:
            Next TaskStep to execute, or None if no steps available
        """
        for step in plan.steps:
            if step.status == "pending":
                # Check if dependencies are met
                deps_met = all(
                    any(s.step_number == dep and s.status == "done" for s in plan.steps)
                    for dep in step.dependencies
                )

                if deps_met or not step.dependencies:
                    return step

        return None

    def is_plan_complete(self, plan: TaskPlan) -> bool:
        """
        Check if all steps are completed.

        Args:
            plan: The TaskPlan to check

        Returns:
            True if all steps are done, False otherwise
        """
        # An empty plan is not a completed plan — all() over zero steps is
        # vacuously True, which would report success without executing anything.
        if not plan.steps:
            return False
        return all(step.status in ["done", "skipped"] for step in plan.steps)

    def has_failed_steps(self, plan: TaskPlan) -> bool:
        """
        Check if any steps have failed.

        Args:
            plan: The TaskPlan to check

        Returns:
            True if any step failed, False otherwise
        """
        return any(step.status == "failed" for step in plan.steps)

    def get_plan_summary(self, plan: TaskPlan) -> str:
        """
        Get a formatted summary of the plan.

        Args:
            plan: The TaskPlan to summarize

        Returns:
            Formatted string with plan summary
        """
        lines = [f"📋 Task Plan: {plan.goal}", ""]

        for step in plan.steps:
            status_icon = {
                "pending": "⏸️",
                "running": "▶️",
                "done": "✅",
                "failed": "❌",
                "skipped": "⏭️"
            }.get(step.status, "❓")

            tool_info = f" [{step.tool_needed}]" if step.tool_needed else ""
            deps_info = f" (deps: {step.dependencies})" if step.dependencies else ""

            lines.append(f"{status_icon} {step.step_number}. {step.description}{tool_info}{deps_info}")

        return "\n".join(lines)
