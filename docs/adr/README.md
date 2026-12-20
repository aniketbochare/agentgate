# Architecture Decision Records

Decisions that shaped AgentGate, recorded when they were made, in the
voice of the engineer who made them. Each record states the context, the
decision, and the consequences we accepted — including the ones that hurt.

| # | Decision |
|---|----------|
| [0001](0001-build-the-gateway-own-the-policy-layer.md) | Build the gateway, own the policy layer |
| [0002](0002-litellm-as-transport-not-router.md) | LiteLLM as transport, not router |
| [0003](0003-langgraph-for-agent-handoffs.md) | LangGraph for agent handoffs |
| [0004](0004-qdrant-with-managed-vertex-option.md) | Qdrant, with a managed Vertex option |
| [0005](0005-rule-based-guardrails-first.md) | Rule-based guardrails first |
| [0006](0006-cost-ladder-routing.md) | Cost-ladder routing |
| [0007](0007-phase3-cloud-seams-scale-to-zero.md) | Phase 3: cloud seams, env-gated, scale-to-zero or not at all |
| [0008](0008-openbao-for-secrets.md) | Secrets in a self-hosted OpenBao vault, behind a provider seam |
| [0009](0009-remote-mcp-with-bearer-auth.md) | The MCP server goes remote: streamable HTTP, bearer auth, fail closed |
| [0010](0010-fine-tuning-as-a-platform-capability.md) | Fine-tuning as a platform capability, behind the eval gate |
| [0011](0011-speech-and-survey-loop.md) | Speech as a governed platform channel, and the survey loop |
| [0012](0012-observability-lgtm-stack.md) | Observability: the Grafana LGTM stack, Alloy as collector |
| [0013](0013-langchain-ecosystem.md) | The LangChain ecosystem: LangSmith as observatory, never as gate |
| [0014](0014-inference-and-mlops.md) | Inference & MLOps: vLLM self-hosting, canary rollouts, a deliberately boring registry |
| [0015](0015-tenant-boundaries.md) | Tenant boundaries: structural isolation gets a credential layer |
| [0016](0016-budget-caps.md) | Budget caps: the control half of cost governance |
| [0017](0017-tenant-erasure.md) | Tenant erasure: one operation, every store, an honest ledger policy |
| [0018](0018-survey-durability.md) | Survey durability: the ledger's sink treatment for the flywheel's fuel |
| [0019](0019-kafka-event-streaming.md) | Kafka event streaming: the outbox, per-tenant partitioning, and a consumer with real jobs |
| [0020](0020-transcript-email.md) | Transcript email: the resolution loop's records artifact, screened and audited |
| [0021](0021-shared-rate-limit-and-budget-state.md) | Shared rate-limit and budget counters: one Redis seam, fail to per-replica |

The design these decisions add up to is written up as
[RFC 0001 — AgentGate platform design](../rfcs/0001-agentgate-platform-design.md),
which links back here from its Alternatives considered section.
