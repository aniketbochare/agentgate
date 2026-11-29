"""Application state: one instance of each subsystem, shared by the API layer.

Everything is in-memory by design (see README trade-offs). The seams are the
classes themselves — Gateway, PromptLibrary, VectorStore — so swapping in
Redis/Postgres later touches construction, not call sites.
"""
from __future__ import annotations

from dataclasses import dataclass

from .gateway import Gateway
from .prompts import PromptLibrary
from .rag import RagService, VectorStore


@dataclass
class State:
    gateway: Gateway
    prompts: PromptLibrary
    rag_store: VectorStore
    rag: RagService


def build_state() -> State:
    gateway = Gateway()
    prompts = PromptLibrary()
    # Seed prompts so the demo (and a first-time reader) sees the library working.
    prompts.create(
        "default",
        "support-assistant",
        "You are a support assistant for {{product}}. Be concise, cite policy where relevant, "
        "and never promise refunds beyond the published policy.",
        note="seed v1",
    )
    prompts.create(
        "default",
        "support-assistant",
        "You are a senior support assistant for {{product}}. Answer in at most three sentences, "
        "cite the policy document for any money-related claim, and offer a human handoff when the "
        "customer is upset.",
        note="seed v2 — tighter, adds handoff guidance",
        activate=False,
    )
    store = VectorStore()
    rag = RagService(store, gateway)
    return State(gateway=gateway, prompts=prompts, rag_store=store, rag=rag)
