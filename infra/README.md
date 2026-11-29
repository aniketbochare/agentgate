# AgentGate demo infrastructure (Terraform)

Provisions everything the Phase 3 cloud seams need, in one project and
one region, at a steady-state cost of $0: the deployed resources are
free-tier (BigQuery, Pub/Sub, Secret Manager at demo volume) or
scale-to-zero (Cloud Run, min-instances 0). The full cost model,
including the one resource class that must never be left running
(Vertex AI Vector Search), is in
[`docs/deployment.md`](../docs/deployment.md).

| Resource | Purpose | Steady-state cost |
|---|---|---|
| Artifact Registry repo `agentgate` | image storage for the deploy workflow | $0 under 0.5 GB; $0.10/GB/mo above |
| Cloud Run service `agentgate` | the demo itself (512 MiB, max 2 instances) | $0 idle; free tier covers demo traffic |
| BigQuery dataset `agentgate_demo` + `ledger_entries` | ledger sink target | $0 under 10 GB storage / 1 TB queries per month |
| Pub/Sub topic `conversation-events` + subscription | `conversation.completed` events | $0 under 10 GB/mo |
| Secret Manager secrets (4, containers only) | provider keys | ~$0.06/secret/mo once a version exists |
| Service account `agentgate-runtime` | runtime identity, per-resource grants | $0 |
| Vertex AI Vector Search index | **not provisioned** — see below | ~$0.30/hr **while deployed** |

## Apply runbook

Prerequisites: Terraform ≥ 1.5, `gcloud` authenticated as a principal
that can create service accounts and IAM bindings in the project
(typically the project owner, for this one-time bootstrap only).

```bash
cd infra
terraform init
terraform plan  -var project=<PROJECT_ID>
terraform apply -var project=<PROJECT_ID>
```

`apply` enables the required APIs itself (`google_project_service`),
creates the registry, dataset, table, topic, secrets and the service —
which initially runs Google's public hello image, because no AgentGate
image exists yet. That is intentional: infrastructure first, app deploy
second, each independently verifiable.

Then, in order:

1. **Set the budget alert** (2 minutes, console-only — Google does not
   expose budget creation to this stack's Terraform without a billing
   account resource): follow the clicks in
   [`docs/deployment.md`](../docs/deployment.md#budget-alert). Do this
   before anything else runs unattended.
2. **Deploy the app** via the GitHub Actions `deploy` workflow
   (Workload Identity Federation setup is also in
   `docs/deployment.md`), or manually:

   ```bash
   gcloud builds submit --tag <REGION>-docker.pkg.dev/<PROJECT_ID>/agentgate/agentgate:latest ..
   gcloud run deploy agentgate --image <REGION>-docker.pkg.dev/<PROJECT_ID>/agentgate/agentgate:latest \
     --region <REGION> --min-instances 0 --max-instances 2 --memory 512Mi
   ```

3. **Add provider keys** (optional; without them the service runs on the
   mock provider):

   ```bash
   printf '%s' "$GEMINI_API_KEY" | gcloud secrets versions add agentgate-gemini-api-key --data-file=-
   # repeat for agentgate-anthropic-api-key, agentgate-xai-api-key, agentgate-groq-api-key
   terraform apply -var project=<PROJECT_ID> -var wire_secret_env=true
   ```

   Cloud Run refuses a revision whose secret has no version, which is
   why the wiring is a separate, defaulted-off step rather than part of
   the first apply.

## Vertex AI Vector Search (manual, bounded)

The store seam (`app/rag/vertex_store.py`) needs an index and a deployed
index endpoint. These are **not** in this stack: a deployed endpoint
bills roughly $0.30/hr (~$7/day, ~$220/mo) for as long as it exists,
which would consume the project's entire sub-$100 budget in two weeks
of idle time. Create them only for a scheduled experiment, record the
ids in the `VERTEX_*` env vars, and undeploy the index the same day:

```bash
gcloud ai indexes create --display-name=agentgate --region=<REGION> ...   # per Google docs
gcloud ai index-endpoints create --display-name=agentgate --region=<REGION>
gcloud ai index-endpoints deploy-index <ENDPOINT_ID> --deployed-index-id=agentgate \
  --index=<INDEX_ID> --region=<REGION>
# … experiment …
gcloud ai index-endpoints undeploy-index <ENDPOINT_ID> --deployed-index-id=agentgate --region=<REGION>
```

## Teardown

```bash
terraform destroy -var project=<PROJECT_ID>
```

Clean by construction: the BigQuery dataset sets
`delete_contents_on_destroy`, the table sets
`deletion_protection = false`, and no resource here holds state the
demo needs after teardown. Two things `destroy` does not reach: image
blobs already pushed to Artifact Registry are deleted with the
repository (they are), and the budget alert from step 1 lives on the
billing account — delete it in the console if the project itself is
being retired.
