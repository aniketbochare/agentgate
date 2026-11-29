variable "project" {
  description = "GCP project ID to provision the AgentGate demo into. The only required input."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run, Artifact Registry and BigQuery. One region, deliberately: the demo has no multi-region requirement and every cross-region hop would be cost and latency for nothing."
  type        = string
  default     = "us-central1"
}

variable "image" {
  description = "Container image for the Cloud Run service. Defaults to Google's public hello placeholder so `terraform apply` succeeds before the first real image is pushed; the deploy workflow (.github/workflows/deploy.yml) replaces it with the Artifact Registry image on every deploy."
  type        = string
  default     = "us-docker.pkg.dev/cloudrun/container/hello"
}

variable "wire_secret_env" {
  description = "When true, the Cloud Run service receives provider API keys from Secret Manager (GEMINI_API_KEY, ANTHROPIC_API_KEY, XAI_API_KEY, GROQ_API_KEY). Only set this after adding a version to each secret (see README.md) — Cloud Run refuses to start a revision whose secret version does not exist. When false (default), the deployed service runs on the mock provider."
  type        = bool
  default     = false
}
