# 0010 — Fine-tuning as a platform capability, behind the eval gate

**Status:** Accepted (2026-11-29)

## Context

The platform already has three ways to change what a model says: a
prompt change (instant, reversible, per tenant), retrieval (grounded,
citable, updates when the documents do), and routing (a different
model entirely). A fourth exists — fine-tuning — and it is the one
most often reached for for the wrong reasons, because it *feels* like
the serious option.

The honest analysis, from operating the production systems this repo
miniaturizes: most "the model won't do X" problems are prompt or
retrieval problems, and fine-tuning a model to fix them buys a
training pipeline, a regression surface and a stale-knowledge problem
in exchange for nothing. But there is a real residue of cases where
fine-tuning is the right tool:

- **Shape, not knowledge.** A high-volume intent needs a very specific
  output shape (a structured resolution summary, a fixed tone) that
  prompting achieves only with a long, expensive system prompt on
  every call. A fine-tuned small model carries the shape in its
  weights and the prompt shrinks.
- **Cost at volume.** A small model (3B class) serving simple,
  high-volume intents costs roughly an order of magnitude less per
  token than a frontier model. At support volumes, that difference is
  the budget.
- **Latency and independence.** A self-hosted small model has no
  provider outage mode and no per-token bill — it is a rung the cost
  ladder can stand on.

What fine-tuning must never be asked to do: teach the model facts
(RAG's job — facts change, weights don't), fix a broken prompt, or
substitute for evaluation. A fine-tuned model is a *release artifact*
and gets treated like one.

## Decision

Build fine-tuning as a **platform pipeline** (`app/finetuning/`),
owning everything around the training run and nothing of the model
research:

```
resolved conversations
  -> dataset builder   guardrail-screened, PII-redacted, deduped,
                       deterministic split, content-hashed manifest
  -> training job      one config-driven LoRA/QLoRA run
                       (PEFT + TRL, optional extra, GPU machine)
  -> eval gate         base vs adapter on the golden set, scored by
                       the eval harness; promotable iff neither
                       faithfulness nor answer relevance regresses
                       more than 0.02 absolute
  -> registry          JSON audit trail: dataset hash, eval scores,
                       status, promoted_by / promoted_at; tenant-
                       scoped, cross-tenant access raises
  -> serving           a promoted adapter becomes a gateway route
                       (OpenAI-compatible endpoint: self-hosted vLLM
                       or hosted fine-tune serving), primary for its
                       tenant with the base chain as fallback
```

Decisions inside the decision:

- **LoRA/QLoRA, small model.** Qwen2.5-3B-Instruct is the reference
  base: the largest class that QLoRA-trains on a free-tier GPU, good
  at short grounded answers, permissively licensed. Adapters are
  small, cheap to store per tenant, and swappable at serving time —
  one base, many tenant adapters is the multi-tenant shape.
- **The gate is enforced in the registry, not in process.** Promotion
  requires a recorded, passing eval — in `ModelRegistry.promote()`,
  where no API parameter can bypass it — plus an identified actor,
  recorded with a timestamp. The promotion *endpoint* additionally
  fails closed without an API key (SECURITY.md).
- **The dataset is curated by the guardrail screen.** The same seam
  that screens live traffic screens training data: PII is redacted
  before it can be learned, and injection-shaped "resolutions" are
  dropped as poisoning attempts. The dataset manifest's hash is
  stored on the registry entry, so "which data made this model" is
  always answerable.
- **Serving is a route, not a subsystem.** A promoted model joins the
  gateway like any other hop — breaker, ledger, fallback included —
  at the bottom of the cost ladder, where simple high-volume intents
  belong. Candidates and retired models get no route, ever.

## Consequences

- Fine-tuning inherits every platform discipline instead of inventing
  parallel ones: the eval harness scores it, the registry audits it,
  the gateway serves it, the ledger prices it (a registered estimate,
  $0.05/1M, derived from GPU rental — labelled an estimate like every
  other price here).
- The training run itself is the one step that does not run in CI or
  in this repo's sandbox: no GPU, and the stack is an optional extra.
  The job's `--dry-run` validates config and data and says so in its
  manifest (`"trained": false`); the real path refuses to start
  without the stack and a CUDA GPU rather than faking a result. That
  is a deliberate honesty boundary, and it is documented wherever the
  pipeline is described.
- A tenant's adapter is only as fresh as its dataset. Resolution and
  survey data (Chapter 3's survey loop) are the flywheel that keeps
  datasets current; retraining cadence is an operational decision the
  registry's history makes visible.
- When *not* to fine-tune is part of the feature: the README section
  and this record both say it, because a platform that makes the
  wrong tool easy has failed at its actual job.
