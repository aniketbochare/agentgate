"""Tool registry for the agent runtime.

Each tool is a plain callable taking a dict of arguments and returning a dict.
Tools are deliberately boring and auditable — in production these are the
seam where you add auth checks, rate limits and per-tool permissions.
"""
from __future__ import annotations

import ast
import operator
from datetime import datetime, timezone
from typing import Callable

from ..rag import RagService

_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_UNOPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _eval_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        return _BINOPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNOPS:
        return _UNOPS[type(node.op)](_eval_node(node.operand))
    raise ValueError("unsupported expression — only + - * / and numbers are allowed")


def calculator(args: dict) -> dict:
    """Safe arithmetic: parses the expression with ast, never eval()."""
    expr = str(args.get("expression", ""))
    try:
        result = _eval_node(ast.parse(expr, mode="eval"))
    except Exception as exc:
        return {"error": f"could not evaluate '{expr}': {exc}"}
    return {"expression": expr, "result": result}


def current_time(args: dict) -> dict:
    return {"utc": datetime.now(timezone.utc).isoformat()}


def human_handoff(args: dict) -> dict:
    """Never 'executes' anything. Returns a handoff marker; the runtime stops
    and surfaces the task to a human with the reason and the trace so far."""
    return {"handoff": True, "reason": str(args.get("reason", "human approval required"))}


def build_tools(rag: RagService, tenant: str) -> dict[str, Callable[[dict], dict]]:
    def rag_query(args: dict) -> dict:
        result = rag.query(tenant=tenant, question=str(args.get("question", "")), k=int(args.get("k", 3)))
        return {"answer": result["answer"], "sources": [s["doc_id"] for s in result["sources"]]}

    return {
        "rag_query": rag_query,
        "calculator": calculator,
        "current_time": current_time,
        "human_handoff": human_handoff,
    }
