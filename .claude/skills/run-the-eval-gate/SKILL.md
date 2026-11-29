---
name: run-the-eval-gate
description: Run, interpret, and extend the AgentGate RAG eval gate (golden set, faithfulness/relevance/context-precision/judge metrics, CI thresholds). Use after changing prompts, retrieval, chunking, embeddings, or the mock provider, or when the gate fails.
---

# Run the eval gate

## Run it

```bash
python -m app.evals.run        # exit 0 = PASS, exit 1 = gate failure
```

It prints per-case results, aggregate metrics, and `CI GATE: PASS/FAIL`
with any below-threshold metric named. The harness
(`app/evals/run.py` + `harness.py` + `dataset.py`) seeds the sample
knowledge base into the app state, runs every golden case through the
real RAG path (LangChain chain when available, classic service
otherwise) on the mock provider, and scores the answers. It is fully
offline and deterministic — a failure is a real regression, not flake.

## The metrics

- **Faithfulness** — fraction of the answer's content words grounded in
  the retrieved context. Drops when the generator adds ungrounded text
  or the `<<CONTEXT>>` grounding contract breaks.
- **Relevance** — overlap between the answer and the question's terms.
  Drops when retrieval returns off-topic chunks or the prompt drifts.
- **Context precision** — fraction of retrieved chunks that are
  relevant. Drops when chunking/embeddings degrade or `k` is too large
  for the corpus.
- **Judge** — an LLM-style judge score (mock-deterministic offline).
  Drops with incoherent or non-responsive answers.

Thresholds live in `app/evals/run.py` (`THRESHOLDS`). They are a
contract, not a dial: **never lower a threshold to make a change pass.**

## Interpreting a failure

1. Find the failing cases in the per-case output; note which metric
   moved and for which questions.
2. Reproduce one case by hand: ingest the seed docs, run the same
   question through `/rag/query` (or `RagChainService.query`), and
   inspect `sources` — is the right chunk retrieved (retrieval problem)
   or retrieved but misused (prompt/generation problem)?
3. Usual suspects, in order: prompt template edits in the Prompt Library
   seed (`rag-answer` in `app/state.py`) that broke the grounding
   contract; chunk-size/overlap changes in `chunk_text`; embedding
   changes (`app/rag/embeddings.py`); `k` changes; mock provider edits
   (the mock grounds on the `<<CONTEXT>>` block — if the markers change,
   faithfulness craters).

## Extending the golden set

Cases live in `app/evals/dataset.py` as question + expected-source +
expected-content entries. Add a case when:

- a new knowledge-base document or article type is introduced,
- a real failure (from a demo, a user report, a Langfuse trace) should
  never recur — encode it exactly as it happened,
- a new tenant/domain is onboarded with distinct vocabulary.

Keep cases answerable from the seed corpus, deterministic on the mock,
and specific (expected source doc-id + a content phrase). After adding,
run the gate twice: once to see the new cases pass on current behaviour,
and confirm the aggregate didn't silently shift.

## After any fix

Full bar, in order: `python -m pytest -q` → `python -m app.evals.run`
(exit 0) → `./demo.sh` (exit 0). Report the aggregate metric line
verbatim in your summary so the reviewer can compare against the
previous run.
