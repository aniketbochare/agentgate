# AgentGate demo infrastructure — one project, one region, nothing
# always-on that bills by the hour.
#
# Cost posture (see docs/deployment.md for the full table): every
# resource here is free-tier or scale-to-zero at demo volume, with ONE
# exception that is deliberately NOT provisioned: a Vertex AI Vector
# Search index endpoint bills ~$0.30/hour for as long as an index is
# deployed to it, so it is created manually, for a bounded experiment,
# and undeployed after — never left in Terraform state.
#
# Apply order inside this file is handled by Terraform's graph; the
# human order is: APIs -> registry + service account -> data resources
# (BigQuery, Pub/Sub, secrets) -> Cloud Run service wired to all three.

provider "google" {
  project = var.project
  region  = var.region
}

locals {
  apis = [
    "run.googleapis.com",
    "artifactregistry.googleapis.com",
    "bigquery.googleapis.com",
    "pubsub.googleapis.com",
    "secretmanager.googleapis.com",
    "aiplatform.googleapis.com",
    "iam.googleapis.com",
  ]

  # Provider secrets: the secret containers live in Terraform, the
  # VALUES never do. Versions are added out-of-band with
  # `gcloud secrets versions add` (see README.md).
  provider_secrets = {
    gemini    = "GEMINI_API_KEY"
    anthropic = "ANTHROPIC_API_KEY"
    xai       = "XAI_API_KEY"
    groq      = "GROQ_API_KEY"
  }

  plain_env = [
    { name = "GOOGLE_CLOUD_PROJECT", value = var.project },
    { name = "BIGQUERY_DATASET", value = google_bigquery_dataset.agentgate.dataset_id },
    { name = "PUBSUB_TOPIC", value = google_pubsub_topic.conversation_events.name },
  ]
}

# ---------------------------------------------------------------------------
# APIs
# ---------------------------------------------------------------------------
resource "google_project_service" "apis" {
  for_each = toset(local.apis)

  service            = each.value
  disable_on_destroy = false # the project may host other things; teardown is scoped to this stack
}

# ---------------------------------------------------------------------------
# Artifact Registry — image storage for the deploy workflow
# ---------------------------------------------------------------------------
resource "google_artifact_registry_repository" "agentgate" {
  location      = var.region
  repository_id = "agentgate"
  format        = "DOCKER"
  description   = "AgentGate demo images (pushed by .github/workflows/deploy.yml)"

  depends_on = [google_project_service.apis]
}

# ---------------------------------------------------------------------------
# Runtime service account — least privilege, one grant per seam
# ---------------------------------------------------------------------------
resource "google_service_account" "runtime" {
  account_id   = "agentgate-runtime"
  display_name = "AgentGate Cloud Run runtime"
  description  = "Identity the Cloud Run service runs as. Grants are per-resource below; there are no project-wide data roles."

  depends_on = [google_project_service.apis]
}

# Ledger sink: insert into this dataset only.
resource "google_bigquery_dataset_iam_member" "ledger_writer" {
  dataset_id = google_bigquery_dataset.agentgate.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.runtime.email}"
}

# Event publisher: publish to this topic only.
resource "google_pubsub_topic_iam_member" "event_publisher" {
  topic  = google_pubsub_topic.conversation_events.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

# Provider keys: read these secrets only (and only when wire_secret_env
# attaches them; the grant itself is harmless without an attachment).
resource "google_secret_manager_secret_iam_member" "key_reader" {
  for_each = google_secret_manager_secret.provider_keys

  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

# Vertex AI (Gemini route + Vector Search seam): project-scoped, because
# Vertex AI's predefined user role is project-scoped. This is the one
# grant broader than a single resource — named here so a reviewer sees
# it was a decision, not an oversight.
resource "google_project_iam_member" "vertex_user" {
  project = var.project
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# ---------------------------------------------------------------------------
# BigQuery — the ledger warehouse (dataset + the sink's table)
# ---------------------------------------------------------------------------
resource "google_bigquery_dataset" "agentgate" {
  dataset_id  = "agentgate_demo"
  location    = var.region
  description = "AgentGate demo warehouse: cost ledger mirror. Free tier covers demo volume by two orders of magnitude."

  # Demo posture: `terraform destroy` should actually tear down,
  # including the data. A production dataset sets this false.
  delete_contents_on_destroy = true

  depends_on = [google_project_service.apis]
}

resource "google_bigquery_table" "ledger_entries" {
  dataset_id = google_bigquery_dataset.agentgate.dataset_id
  table_id   = "ledger_entries"
  description = "Mirror of the gateway cost ledger, written by BigQueryLedgerSink (app/gateway/sinks.py)."

  schema = jsonencode([
    { name = "tenant", type = "STRING", mode = "REQUIRED" },
    { name = "provider", type = "STRING", mode = "REQUIRED" },
    { name = "model", type = "STRING", mode = "REQUIRED" },
    { name = "tokens_in", type = "INT64", mode = "REQUIRED" },
    { name = "tokens_out", type = "INT64", mode = "REQUIRED" },
    { name = "cost_usd", type = "FLOAT64", mode = "REQUIRED" },
    { name = "latency_ms", type = "FLOAT64", mode = "REQUIRED" },
    { name = "ok", type = "BOOL", mode = "REQUIRED" },
    { name = "error", type = "STRING", mode = "NULLABLE" },
    { name = "cached", type = "BOOL", mode = "REQUIRED" },
    { name = "recorded_at", type = "TIMESTAMP", mode = "REQUIRED" },
  ])

  deletion_protection = false # demo teardown, as with the dataset
}

# ---------------------------------------------------------------------------
# Pub/Sub — conversation.completed events
# ---------------------------------------------------------------------------
resource "google_pubsub_topic" "conversation_events" {
  name = "conversation-events"

  depends_on = [google_project_service.apis]
}

# Pull subscription standing in for the downstream consumer (an eval
# trigger or analytics loader). Nothing in the demo drains it yet; it
# exists so the topic's consumer contract is visible in the stack.
resource "google_pubsub_subscription" "conversation_events_eval" {
  name  = "conversation-events-eval"
  topic = google_pubsub_topic.conversation_events.name

  ack_deadline_seconds = 20
  expiration_policy {
    ttl = "" # never auto-delete: a demo subscription expiring silently is a debugging trap
  }
}

# ---------------------------------------------------------------------------
# Secret Manager — containers only; values are added out-of-band
# ---------------------------------------------------------------------------
resource "google_secret_manager_secret" "provider_keys" {
  for_each = local.provider_secrets

  secret_id = "agentgate-${lower(each.value)}"
  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# ---------------------------------------------------------------------------
# Cloud Run — the demo service, scale-to-zero sizing
# ---------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "agentgate" {
  name     = "agentgate"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.runtime.email

    scaling {
      min_instance_count = 0 # scale to zero: an idle demo costs $0
      max_instance_count = 2 # the blast-radius cap, not a capacity plan
    }

    containers {
      image = var.image

      ports {
        container_port = 8080 # Cloud Run injects PORT=8080; the image honours $PORT
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      dynamic "env" {
        for_each = local.plain_env
        content {
          name  = env.value.name
          value = env.value.value
        }
      }

      dynamic "env" {
        for_each = var.wire_secret_env ? local.provider_secrets : {}
        content {
          name = env.value
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.provider_keys[env.key].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  depends_on = [google_project_service.apis]
}

# The demo is public by design (it is a portfolio artifact). A private
# deployment deletes this block and puts the service behind IAP or a
# load balancer with authentication.
resource "google_cloud_run_v2_service_iam_member" "public" {
  name     = google_cloud_run_v2_service.agentgate.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}
