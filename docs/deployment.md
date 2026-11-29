# Deployment — AgentGate demo on Google Cloud

Status: implemented (Phase 3). The pipeline, Terraform and cloud seams
are in the repo and unit-tested offline. The one step not yet executed
is the first real deploy, which waits on a single input: a GCP project
ID owned by the operator. Everything after that input is the runbook in
§4.

Design constraint, stated once and applied everywhere below: **this is
a demo with a hard budget ceiling of $100 total, not a production
deployment.** Every choice in this document is the cheap option that
keeps the production shape visible — scale-to-zero over always-on,
free tiers over provisioned capacity, seams over services. Where the
cheap option has a real cost (latency, durability, a named gap), the
cost is stated next to the choice.

## 1. What runs where

```mermaid
flowchart LR
    Dev([Developer]) -->|push / PR| CI[CI — GitHub Actions<br/>pytest · eval gate · docker build]
    Dev -->|manual dispatch +<br/>environment approval| DEP[Deploy workflow<br/>workflow_dispatch only]
    DEP -->|WIF — no key files| AR[(Artifact Registry<br/>agentgate images)]
    DEP --> CR[Cloud Run — agentgate<br/>min 0 · max 2 · 512Mi]
    AR -->|image| CR
    CR -->|BIGQUERY_DATASET| BQ[(BigQuery<br/>agentgate_demo.ledger_entries)]
    CR -->|PUBSUB_TOPIC| PS[Pub/Sub<br/>conversation-events]
    CR -.->|vertex_ai/ route, ADC| VX[Vertex AI<br/>Gemini serving]
    CR -.->|VERTEX_* env, manual only| VS[Vertex Vector Search<br/>NOT in Terraform — §5]
    TF[Terraform — infra/<br/>one-time apply] -.->|provisions| AR
    TF -.-> BQ
    TF -.-> PS
    TF -.-> CR
```

Two writers touch the Cloud Run service, deliberately: Terraform owns
the infrastructure (service shape, env wiring, IAM), the deploy
workflow owns the app revision (image). The known consequence is image
drift in `terraform plan` after workflow deploys; the operating rule is
that the workflow is the only thing that changes the image, and a
Terraform re-apply passes `-var image=<currently deployed image>` or
accepts the diff. The alternative — Terraform-only deploys — was
rejected because app deploys would inherit infra-apply latency and
risk; the alternative of workflow-only was rejected because IAM and
data resources deserve reviewable, stateful management.

## 2. Cost model

Assumptions, so the numbers can be argued with: a demo month is ~100
chat turns/day in active weeks and idle otherwise; the public URL gets
bot traffic in the low hundreds of requests/day; nothing else calls the
service.

| Component | Free tier / pricing basis | Expected at demo volume | What would break the budget |
|---|---|---|---|
| Cloud Run | 2M requests, 360k GB-s, 180k vCPU-s free monthly | $0 (idle = scaled to zero; traffic is 3 orders of magnitude under the free tier) | Sustained load past the free tier — bounded by max-instances 2 to ≈ $25/mo worst case at 24/7 saturation of both instances |
| Artifact Registry | 0.5 GB free, then $0.10/GB/mo | $0 (≈200 MB image, a handful of tags) | Nothing realistic |
| BigQuery | 10 GB storage, 1 TB queries free monthly | $0 (≈3k ledger rows/mo ≈ 1 MB) | Nothing realistic |
| Pub/Sub | First 10 GB/mo free | $0 (events are ~1 KB) | Nothing realistic |
| Vector storage | Qdrant self-hosted in the default deploy (Pinecone serverless free tier / self-hosted Elastic are the env-selected alternatives — ADR 0004) | $0 | Switching the deploy to Vertex Vector Search — excluded from the automation on purpose; see the next row |
| Secret Manager | $0.06 per active secret version/mo | ≈ $0.25/mo once 4 provider keys are added | Nothing realistic |
| Secrets vault (OpenBao, self-hosted, optional) | Open source (MPL-2.0); one local container, no per-secret pricing | $0 — not part of the Cloud Run deploy (see the secrets note below §2) | The dev-mode shape is demo-only (in-memory, well-known root token); a production vault needs infra/openbao/config.hcl + a managed unseal story (ADR 0008) |
| Vertex AI Gemini (via LiteLLM route) | Per-token, Gemini Flash list prices | ≤ $1.50/mo at the assumed volume | A runaway client looping calls — bounded by the gateway's per-tenant rate limiter and max-instances |
| **Vertex AI Vector Search endpoint** | **≈ $0.30/hr while an index is deployed** | **$0 — not provisioned** | **Leaving one deployed: ≈ $7/day, ≈ $220/mo. This is the single line item that can eat the $100 ceiling unattended.** |
| GitHub Actions | Free for public repos; CI run ≈ 4 min | $0 | Nothing realistic |
| **Total** | | **$0 idle; < $5 in an active demo month** | |

A note on the two secrets rows: they are alternatives, not layers.
The deployed demo uses Secret Manager — containers in Terraform,
values added by hand, read by Cloud Run at revision start. The
self-hosted shape is OpenBao (ADR 0008): `OPENBAO_ADDR` flips the
app's secrets provider from env to a KV v2 read at startup, under a
read-only policy with the file audit device on, at $0 and with
custody in-house. It is deliberately *not* the Cloud Run pattern —
a scale-to-zero service cannot host its own always-on vault — so
OpenBao serves local and VM-shaped deployments, and on Cloud Run
the honest choices are Secret Manager or an externally hosted vault
at a stable endpoint, which the same seam reaches via `OPENBAO_ADDR`
alone.

### Budget alert

A GCP budget is an alarm, not a valve: it emails, it does not stop
spend. (The hard-stop pattern — budget → Pub/Sub → Cloud Function that
disables billing — exists and is deliberately not built here: it is
three more always-managed components to protect a stack whose only
unbounded line item has been removed by construction.) Set the alarm
anyway; it is the tripwire for the Vector Search mistake above.

Console clicks, once, before the first unattended run:

1. Billing → **Budgets & alerts** → **Create budget**.
2. Name: `agentgate-demo-cap`. Scope: the demo project only.
3. Amount: **$50** (half the ceiling, so the alert fires with room to act).
4. Thresholds: 50%, 90%, 100% of budget, email to the operator.
5. Save. Verify by Billing → Budgets showing the budget at $0 / $50.

## 3. One-time setup

### 3.1 Infrastructure

```bash
cd infra
terraform init
terraform apply -var project=<PROJECT_ID>
```

What this creates, and the review points, are in
[`infra/README.md`](../infra/README.md). The runtime service account's
grants are per-resource (dataset, topic, named secrets) with one named
exception: `roles/aiplatform.user` is project-scoped because Vertex
AI's predefined roles are.

### 3.2 Workload Identity Federation (deploy authentication)

No service-account key files. The deploy workflow exchanges GitHub's
OIDC token for a 1-hour access token, scoped by an attribute condition
to this one repository. The cost of that property is ~15 minutes of
one-time setup:

```bash
PROJECT=<PROJECT_ID>
REPO=aniketbochare/agentgate

gcloud iam workload-identity-pools create github \
  --project=$PROJECT --location=global --display-name="GitHub Actions"

gcloud iam workload-identity-pools providers create-oidc github-actions \
  --project=$PROJECT --location=global \
  --workload-identity-pool=github \
  --display-name="GitHub Actions OIDC" \
  --issuer-uri="https://token.actions.githubusercontent.com" \
  --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository" \
  --attribute-condition="assertion.repository=='${REPO}'"

gcloud iam service-accounts create agentgate-deployer \
  --project=$PROJECT --display-name="AgentGate GitHub deployer"

POOL_ID=$(gcloud iam workload-identity-pools describe github \
  --project=$PROJECT --location=global --format='value(name)')

gcloud iam service-accounts add-iam-policy-binding \
  agentgate-deployer@$PROJECT.iam.gserviceaccount.com \
  --project=$PROJECT --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/${POOL_ID}/attribute.repository/${REPO}"

# What the deployer may do: administer Cloud Run, push images, and act
# as the runtime account. Nothing else.
gcloud projects add-iam-policy-binding $PROJECT \
  --member="serviceAccount:agentgate-deployer@$PROJECT.iam.gserviceaccount.com" \
  --role=roles/run.admin
gcloud projects add-iam-policy-binding $PROJECT \
  --member="serviceAccount:agentgate-deployer@$PROJECT.iam.gserviceaccount.com" \
  --role=roles/artifactregistry.writer
gcloud iam service-accounts add-iam-policy-binding \
  agentgate-runtime@$PROJECT.iam.gserviceaccount.com \
  --project=$PROJECT --role=roles/iam.serviceAccountUser \
  --member="serviceAccount:agentgate-deployer@$PROJECT.iam.gserviceaccount.com"
```

Repository configuration (Settings → Secrets and variables → Actions →
Variables — these are identifiers, not secrets, and belong in vars):

| Variable | Value |
|---|---|
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | `projects/<PROJECT_NUMBER>/locations/global/workloadIdentityPools/github/providers/github-actions` |
| `GCP_DEPLOY_SERVICE_ACCOUNT` | `agentgate-deployer@<PROJECT_ID>.iam.gserviceaccount.com` |
| `GCP_ARTIFACT_REGISTRY_REPO` | `agentgate` (the Terraform default; the workflow falls back to this when unset) |

And one environment: Settings → Environments → **production**. Add the
operator as a required reviewer. The deploy job declares
`environment: production`, so every dispatch waits for that approval —
this, plus `workflow_dispatch`-only triggering, is the control that
keeps a public demo URL from ever serving an unreviewed build.

## 4. Deploy runbook

Preconditions: CI green on the commit being deployed (the deploy
workflow does not re-run tests or the eval gate — see §6, known gaps);
budget alert set (§2); §3 complete.

1. Actions → **deploy** → Run workflow. Inputs: `gcp_project`, `region`
   (default `us-central1`). Approve the `production` environment when
   prompted.
2. The workflow builds the image, pushes it to Artifact Registry tagged
   with the commit SHA, deploys with `--min-instances 0
   --max-instances 2 --memory 512Mi --cpu 1`, and prints the service
   URL into the run summary.
3. Verify, in order:
   - `curl <URL>/health` → `{"status":"ok",...}` (first request after
     idle pays the cold start, §5).
   - `<URL>/` serves the console; send one chat as tenant `default`.
   - `curl <URL>/gateway/stats` → `ledger_sink` reads
     `BigQueryLedgerSink` and `total_requests` increments.
   - BigQuery rows appear after 50 ledger entries (the sink's batch
     size) — at demo volume that is a deliberate wait, not a fault;
     the in-memory stats endpoint is the real-time view.

The equivalent one-command manual path, for when Actions is not the
tool at hand:

```bash
gcloud run deploy agentgate \
  --source . --project <PROJECT_ID> --region us-central1 \
  --allow-unauthenticated --min-instances 0 --max-instances 2 --memory 512Mi
```

(`--source` builds from the Dockerfile via Cloud Build; it skips the
Artifact Registry tagging discipline of the workflow, which is why it
is the fallback and not the path.)

## 5. Trade-offs taken, with their costs

| Decision | Alternative | Cost accepted |
|---|---|---|
| Cloud Run min-instances 0 | min-instances 1 (≈ $15/mo idle) | Cold start of ~1–3 s on the first request after idle (Python + dependency import). Named in the console's favour: a demo visitor waits once; the budget never pays for nobody. |
| Manual dispatch + environment approval | Deploy on every push to main | One human click per deploy; in exchange the public URL never serves an unreviewed or eval-red build unnoticed. |
| Public, unauthenticated service | IAP / authenticated access | Anyone can call the demo. Abuse is bounded by per-tenant rate limiting (10 rps sustained per tenant) and max-instances 2; the realistic worst case is the free tier being consumed and the demo throttling, not a bill. |
| BigQuery sink batches at 50 rows, drops a failed batch | Streaming insert per row, or a retry queue | Ledger rows can lag (up to 49 entries) and a failed batch is a gap in the warehouse — recorded on the sink (`insert_errors`, `dropped_batches`) and never allowed to fail a chat. The in-memory ledger behind `/gateway/stats` remains the live source. |
| Pub/Sub emission is fire-and-forget | Publish synchronously, fail the chat on broker error | Events can be lost if the process dies between completion and publish. Accepted because events are an integration surface; the ledger, not the event stream, is the record. |
| Vector Search excluded from Terraform | Provision it like everything else | Enabling the Vertex store is a manual, multi-command detour (`infra/README.md`). Accepted because its billing shape (≈ $0.30/hr, no scale-to-zero) is the one shape this budget cannot absorb. |
| One region (us-central1) | Multi-region | A region outage is a demo outage. There is no demo requirement that justifies a second region's cost or complexity. |
| Optional cloud deps outside the core image | One image with every extra installed | The deployed demo runs the seams in their offline configuration unless an operator rebuilds with `requirements-optional.txt` layered in. Accepted: image stays small, boot stays fast, and enabling a seam in production is a deliberate build change, not an env var away from a surprise bill. |

## 6. Failure modes and known gaps

| Failure / gap | Behaviour | Detection |
|---|---|---|
| Secret env wired before a secret has a version | Cloud Run refuses the new revision; the previous revision keeps serving 100% of traffic | Deploy step fails loudly; fix is `gcloud secrets versions add` then redeploy |
| Eval gate red on the deployed SHA | Nothing technical prevents dispatching a red commit — the gate is in CI, the deploy is manual | Process control: §4 precondition. Closing this properly means making deploy verify the CI conclusion for the SHA; noted, not built |
| Sink insert errors (BigQuery) | Batch dropped after recording the error; chats unaffected | `sink.insert_errors` / `dropped_batches`; `/gateway/stats` shows `ledger_sink_errors` for append-time failures |
| Publisher unavailable (Pub/Sub) | Events dropped silently at the gateway (fire-and-forget) | None in-band — by design; consumers must treat the stream as lossy |
| Vertex endpoint left deployed after an experiment | ≈ $7/day burn | The $50 budget alert fires within a week; teardown step is the last command of the experiment runbook in `infra/README.md` |
| Presidio requested but not installed (or spaCy model missing) | Guardrails fall back to the rules engine | `guardrail_pii_fallback` log event; `pii_engine_active: "rules"` in `/gateway/stats` — visible, never silent |
| Region outage | Demo down | Accepted (§5) |

## 7. Teardown

```bash
cd infra && terraform destroy -var project=<PROJECT_ID>
```

plus deleting the §2 budget in the console if the project itself is
retired. Details and the two resources destroy does not reach are in
[`infra/README.md`](../infra/README.md#teardown).
