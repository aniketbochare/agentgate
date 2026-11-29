#!/usr/bin/env bash
# Seed the local OpenBao vault for AgentGate (ADR 0008) — idempotent.
#
#   docker compose --profile openbao up -d   # dev-mode vault on :8200
#   ./scripts/seed-vault.sh
#
# What it does, each step safe to re-run:
#   1. enables the KV v2 engine at secret/ (skipped if already enabled)
#   2. writes the least-privilege "agentgate" policy from
#      infra/openbao/agentgate-policy.hcl (same content every run)
#   3. writes PLACEHOLDER values at secret/agentgate — only when the
#      document does not exist yet, so re-running never clobbers keys
#      you have already replaced with real ones
#   4. enables the file audit device (best effort — see the note it
#      prints when the dev container can't take it)
#
# The placeholders are inert strings, not credentials. Replace them
# with your own keys (printed at the end) before expecting live
# providers; the app itself runs fully offline without any of them.
#
# Auth: uses OPENBAO_TOKEN if set, else the compose dev-mode root
# token. Against a real (non-dev) vault, log in first (`bao login`)
# or export a token with policy-write rights — seeding is an operator
# act, and the app's own read-only policy deliberately cannot do it.
set -euo pipefail
cd "$(dirname "$0")/.."

export BAO_ADDR="${OPENBAO_ADDR:-http://127.0.0.1:8200}"
export BAO_TOKEN="${OPENBAO_TOKEN:-dev-only-root-token}"

if ! command -v bao >/dev/null 2>&1; then
  echo "error: the 'bao' CLI is not on PATH." >&2
  echo "Install OpenBao (https://openbao.org/downloads) or run this script" >&2
  echo "inside the container:  docker compose exec openbao sh" >&2
  exit 1
fi

echo "==> Vault: $BAO_ADDR"
bao status >/dev/null

echo "==> KV v2 engine at secret/"
if bao secrets list -format=json | grep -q '"secret/"'; then
  echo "    already enabled — skipping"
else
  bao secrets enable -path=secret -version=2 kv
fi

echo "==> Policy: agentgate (infra/openbao/agentgate-policy.hcl)"
bao policy write agentgate infra/openbao/agentgate-policy.hcl

echo "==> Placeholder document at secret/agentgate"
if bao kv get secret/agentgate >/dev/null 2>&1; then
  echo "    already exists — leaving its values untouched"
else
  bao kv put secret/agentgate \
    ANTHROPIC_API_KEY=PLACEHOLDER \
    GEMINI_API_KEY=PLACEHOLDER \
    XAI_API_KEY=PLACEHOLDER \
    GROQ_API_KEY=PLACEHOLDER \
    FIREWORKS_API_KEY=PLACEHOLDER \
    NEBIUS_API_KEY=PLACEHOLDER \
    TOGETHER_API_KEY=PLACEHOLDER \
    PINECONE_API_KEY=PLACEHOLDER \
    ELASTIC_API_KEY=PLACEHOLDER \
    AGENTGATE_MCP_TOKEN=PLACEHOLDER \
    AGENTGATE_API_KEY=PLACEHOLDER \
    FINETUNED_API_KEY=PLACEHOLDER \
    VLLM_API_KEY=PLACEHOLDER \
    ELEVENLABS_API_KEY=PLACEHOLDER \
    SPEECH_STT_API_KEY=PLACEHOLDER \
    SPEECH_TTS_API_KEY=PLACEHOLDER \
    SLACK_ALERT_WEBHOOK_URL=PLACEHOLDER \
    GRAFANA_ADMIN_PASSWORD=PLACEHOLDER \
    LANGSMITH_API_KEY=PLACEHOLDER \
    BRAINTRUST_API_KEY=PLACEHOLDER
fi
echo "==> File audit device (every secret read leaves a record)"
if bao audit list -format=json 2>/dev/null | grep -q '"file/"'; then
  echo "    already enabled — skipping"
elif bao audit enable file file_path=/openbao/logs/audit.log 2>/dev/null; then
  echo "    enabled -> /openbao/logs/audit.log (inside the vault container)"
else
  echo "    NOTE: could not enable it automatically — in dev mode the"
  echo "    /openbao/logs directory must exist in the container first:"
  echo "      docker compose exec openbao mkdir -p /openbao/logs"
  echo "      bao audit enable file file_path=/openbao/logs/audit.log"
  echo "    Do this before trusting the vault with real keys: without the"
  echo "    audit device, reads are not recorded anywhere."
fi

cat <<'EOF'

Done. The vault now holds placeholders. Put YOUR keys in — they never
leave your machine, and this script will not overwrite them on re-runs:

  bao kv patch secret/agentgate ANTHROPIC_API_KEY=<your key>
  bao kv patch secret/agentgate GEMINI_API_KEY=<your key>
  # …same shape for XAI_API_KEY, GROQ_API_KEY, PINECONE_API_KEY,
  # ELASTIC_API_KEY — add only the ones you use.

Then start the app against the vault:

  export OPENBAO_ADDR=http://localhost:8200
  export OPENBAO_TOKEN=dev-only-root-token
  uvicorn app.main:app --port 8000
EOF
