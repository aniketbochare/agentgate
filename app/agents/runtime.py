"""A small, deterministic agent runtime.

Design choices worth defending in an interview:

- The *policy* (which tool to call next) is separated from the *runtime*
  (loop, step budget, trace, handoff handling). Here the policy is a
  deterministic rule-based planner so the demo runs offline; in production
  the same runtime can host an LLM planner that emits the same step objects.
- Every step is recorded in a trace that is returned to the caller — an agent
  you cannot audit is an agent you cannot ship.
- `human_handoff` is a first-class terminal state, not an error: some tasks
  (angry customer, refund above a limit, anything irreversible) should stop
  and wait for a person, with the trace attached for context.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

_HANDOFF_WORDS = ("angry", "furious", "lawyer", "legal action", "escalate", "cancel my account", "human")
_MATH_HINT = re.compile(r"\d\s*[-+*/]\s*\d")
_TIME_WORDS = ("time", "today's date", "what day")


@dataclass
class Step:
    index: int
    tool: str
    arguments: dict
    result: dict


@dataclass
class AgentResult:
    status: str  # "completed" | "needs_human" | "max_steps"
    answer: str
    trace: list[Step] = field(default_factory=list)


class AgentRuntime:
    def __init__(self, tools: dict[str, Callable[[dict], dict]], max_steps: int = 5):
        self.tools = tools
        self.max_steps = max_steps

    # -- policy ---------------------------------------------------------------
    def _plan(self, task: str) -> list[tuple[str, dict]]:
        """Deterministic planner: task text -> ordered tool calls.

        Handoff is checked first and short-circuits everything else: safety
        beats helpfulness.
        """
        lowered = task.lower()
        if any(w in lowered for w in _HANDOFF_WORDS):
            return [("human_handoff", {"reason": f"task matched a human-review trigger: '{task[:80]}'"})]
        steps: list[tuple[str, dict]] = []
        math = _MATH_HINT.search(task)
        if math:
            expr = re.search(r"\d[\d\s+\-*/().]*\d|\d", task)
            if expr:
                steps.append(("calculator", {"expression": expr.group(0).strip()}))
        if any(w in lowered for w in _TIME_WORDS):
            steps.append(("current_time", {}))
        if not steps:
            # Default behaviour for an information task: answer from the docs.
            steps.append(("rag_query", {"question": task}))
        return steps

    # -- runtime ----------------------------------------------------------------
    def run(self, task: str) -> AgentResult:
        trace: list[Step] = []
        plan = self._plan(task)[: self.max_steps]
        findings: list[str] = []
        for i, (tool_name, args) in enumerate(plan, start=1):
            tool = self.tools.get(tool_name)
            if tool is None:
                result = {"error": f"unknown tool '{tool_name}'"}
            else:
                result = tool(args)
            trace.append(Step(index=i, tool=tool_name, arguments=args, result=result))
            if result.get("handoff"):
                return AgentResult(
                    status="needs_human",
                    answer=(
                        "This task needs a human. Reason: "
                        + str(result.get("reason", ""))
                        + f" (stopped after {i} step(s); full trace attached)"
                    ),
                    trace=trace,
                )
            if "answer" in result:
                findings.append(str(result["answer"]))
            elif "result" in result:
                findings.append(f"{args.get('expression', '')} = {result['result']}")
            elif "utc" in result:
                findings.append(f"Current UTC time: {result['utc']}")
        answer = " ".join(findings) if findings else "Task completed with no findings."
        return AgentResult(status="completed", answer=answer, trace=trace)
