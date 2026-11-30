# Watch it work — the three-act demo

The live demo script for AgentGate: three acts, each proving one of the platform's three claims — **Trust**, **Governance**, **Resolution**. Everything runs offline with zero keys unless a step says otherwise; total runtime about ten minutes with narration. The scripted version of the full walkthrough is `./demo.sh` (boots the real server and exercises every subsystem in 11 numbered steps, ending with the eval scorecard) — use it as the rehearsal and the fallback if a live demo goes sideways.

## Setup (before the audience arrives)

```bash
git clone https://github.com/aniketbochare/agentgate && cd agentgate
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q # expect: 401 passed in the full environment (SDK-dependent MCP tests skip in a core-only install)
python -m app.evals.run # expect: CI GATE: PASS (see Act preamble numbers)
uvicorn app.main:app --port 8000
curl -s localhost:8000/health # {“status”:“ok”, …}
```
Open http://localhost:8000 in the browser. Pre-flight numbers to say out loud before Act 1 — they frame everything that follows: “401 tests, all offline. The eval gate is green: faithfulness 0.940, answer relevance 0.938, context precision 0.552 — that third number is low on purpose, and I’ll tell you exactly why and what fixes it — judge 0.869.”

## Act 1 — Trust: a grounded, cited answer from an injected knowledge base

The claim being proven: the bot answers from your documents, shows its receipts, and the whole loop works by voice.

In the console, set tenant: default, mode: Ask the docs. Ask: “How long do I have to get a refund?” — Expected: a grounded answer from the bundled NimbusDesk refund policy (“within 30 days”), with the sources line naming the document and the reply footer showing the serving provider/model/cost (offline: mock · mock-1 · $0-ish estimated).

Now inject knowledge live. In the Knowledge Base panel, paste an article the system has never seen — title: Demo Day Policy, text: For Demo Day only, refunds are extended to 60 days for orders placed at the booth. Mention code DEMODAY at checkout. Click Add article. Expected: the article appears in the list with its chunk count (1 chunk for a short article), stored under the selected tenant only.

Ask again: “How long do I have to get a refund if I ordered at the booth?” — Expected: the answer now cites the injected article as [kb-…] alongside (or instead of) the bundled policy doc — the citation changed because the knowledge changed, with no redeploy and no code touch. Say the line: “You just changed what the bot knows, in production, from the console. That is the knowledge-base injection path, and it is tenant-scoped — watch.”

Switch tenant: acme and ask the same booth question. Expected: the answer falls back to the standard 30-day policy — the injected article does not exist for acme. Tenant isolation is structural (separate store instances/collections), not a filter someone can forget.

Voice beat: click the microphone button and say the refund question. Expected: the Web Speech API transcribes it into the input box; send it; enable Speak replies and the answer is read back (browser speechSynthesis by default; ElevenLabs if a key is pasted into Settings — browser-side only). The voice-flow panel lights STT → Guardrails → LLM Gateway → RAG/Agent → TTS in sequence.

Cleanup (optional, proves the full lifecycle): delete the article from the KB panel and re-ask — the citation reverts.

The same act from the command line, for an engineering audience:

```bash
curl -s -X POST localhost:8000/rag/articles -H ‘content-type: application/json’ \
-d ‘{“tenant”:“default”,“title”:“Demo Day Policy”,“text”:“For Demo Day only, refunds are extended to 60 days for orders placed at the booth.”}’
curl -s -X POST localhost:8000/rag/query -H ‘content-type: application/json’ \
-d ‘{“tenant”:“default”,“question”:“How long do I have to get a refund if I ordered at the booth?”}’
# -> answer text + sources including the kb- article id
curl -s localhost:8000/rag/articles?tenant=default # list with chunk counts
curl -s -X DELETE localhost:8000/rag/articles/<article_id>?tenant=default
```
## Act 2 — Governance: kill the provider, watch the platform absorb it

The claim being proven: resilience is policy, executed in the open — breaker, fallback, ledger — not a hope.

Offline version (no keys, always works):

In the console set tenant: flaky, mode Chat, send: “Are you up?” Expected: a normal streamed answer — but the reply footer names the fallback model (mock-1), because flaky’s primary (mock-unstable) fails on demand by construction.

Run curl -s localhost:8000/gateway/stats | python3 -m json.tool. Expected, and narrate each: the ledger shows the failed primary attempt as an error entry and the successful fallback entry for the same request; the breaker state for the dead model progresses toward open (3 consecutive failures); per-tenant totals separate flaky’s costs from everyone else’s. “Every hop is in the ledger — including the failures. Reliability has a paper trail.”

Rate-limit beat: in a terminal, fire a burst — for i in $(seq 1 25); do curl -s -o /dev/null -w ‘%{http_code}\n’ -X POST localhost:8000/gateway/chat -H ‘content-type: application/json’ -d ‘{“tenant”:“burst”,“user_message”:“hi”}’; done | sort | uniq -c. Expected: the first ~20 return 200 (burst bucket), the rest return 429 with a Retry-After header. One tenant’s burst cannot become everyone’s outage.

Cache beat: send the identical chat request twice as the same tenant and compare /gateway/stats — the second response is a cache hit and ledgers at $0.00. Then activate prompt v2 (POST /prompts/default/support-assistant/activate/2) and send it again: it is a miss, because the cache key includes the prompt version — activating a new prompt invalidates the old prompt’s cached answers by construction.

With-keys version (the cost ladder, if keys are set): set tenant: acme and chat.

Expected: the footer names the ladder’s first live rung — with GROQ_API_KEY set, groq · openai/gpt-oss-120b · $0.000000 (free tier); unset the Groq key and restart, and the same tenant is served by Gemini, then would fall to Claude, then Grok. Same question, three tenants (gemini-live, claude-live, grok-live), three lines in the ledger at three prices — routing made visible.

The scripted equivalent of this act is steps 5–6 of ./demo.sh (“flaky tenant: primary is down, fallback answers” → the cost/latency/error ledger).

## Act 3 — Resolution: the agent that stops and asks a human

The claim being proven: the handoff is a real pause in a checkpointed state machine, not a status flag.

First, competence: set mode: Agent task and send: “What is 12 * 8 + 4?” Expected: the answer (100) with the full tool trace visible — plan, calculator call, result, finalize. The agent shows its work.

Now the money beat. Send: “I am furious about a double charge, cancel my account, I want a human.” Expected: the run does not complete. The console shows the run paused at the handoff with Approve / Decline buttons — behind them, the LangGraph graph has executed interrupt(), checkpointed its state under a thread_id, and is genuinely stopped. Say the line: “The agent recognized an account action by an angry customer as a human’s job, and it is parked — state saved — until a person decides. It will wait an hour or a week exactly like this.”

Click Approve. Expected: the run resumes from the checkpoint (POST /agents/resume {thread_id, approved: true} → Command(resume=…)), applies the decision, and finalizes with a completed trace. Re-run the task and click Decline to show the other branch: the agent finalizes without performing the action.

Command-line equivalent:

```bash
curl -s -X POST localhost:8000/agents/run -H ‘content-type: application/json’ \
-d ‘{“task”:“I am furious about a double charge, cancel my account, I want a human”}’
# -> status paused, thread_id in the response
curl -s -X POST localhost:8000/agents/resume -H ‘content-type: application/json’ \
-d ‘{“thread_id”:“<thread_id>”,“approved”:true}’
# -> run completes with the human decision in the trace
```
Closing beat (30 seconds, always do it): run python -m app.evals.run live. Show the scorecard — 0.940 / 0.938 / 0.552 / 0.869 — and CI GATE: PASS. Then the closing line: “Tests prove the code does what it says. This gate proves the system still answers well — and it can fail a build. That is the difference between measuring quality and enforcing it.” If the audience is senior, weaken a prompt live (activate a sloppier version), re-run, and let them watch the gate go red.
