output "service_url" {
  description = "Public URL of the deployed demo (the console is served at the root)."
  value       = google_cloud_run_v2_service.agentgate.uri
}

output "artifact_registry_repo" {
  description = "Artifact Registry repository the deploy workflow pushes to (set as the GCP_ARTIFACT_REGISTRY_REPO repo variable if renamed)."
  value       = "${var.region}-docker.pkg.dev/${var.project}/${google_artifact_registry_repository.agentgate.repository_id}"
}

output "bigquery_dataset" {
  description = "Dataset the ledger sink writes to (matches the BIGQUERY_DATASET env var on the service)."
  value       = google_bigquery_dataset.agentgate.dataset_id
}

output "pubsub_topic" {
  description = "Topic conversation.completed events are published to (matches the PUBSUB_TOPIC env var on the service)."
  value       = google_pubsub_topic.conversation_events.name
}

output "runtime_service_account" {
  description = "Service account the Cloud Run service runs as (all grants are per-resource in main.tf)."
  value       = google_service_account.runtime.email
}
