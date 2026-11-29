"""AgentGate — a production-style GenAI platform in miniature.

Subsystems:
  gateway  — multi-provider LLM gateway with routing, fallback and a cost ledger
  prompts  — versioned Prompt Library with experiments and rollback
  rag      — ingestion + retrieval + grounded answers with citations
  agents   — small agent runtime with tools and human-in-the-loop handoff
  evals    — golden-dataset eval harness used as a CI gate
"""
