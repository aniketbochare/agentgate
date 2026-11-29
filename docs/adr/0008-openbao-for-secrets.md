# 0008 — Secrets in a self-hosted OpenBao vault, behind a provider seam

**Status:** Accepted (2026-11-29)

## Context

Until now the platform's secrets lived where every subsystem could
read them directly: the process environment, populated from shell
exports and `.env` files. That is the right shape for a laptop demo
and the wrong story for anything else — no access control finer than
"has the file", no record of who read what, no way to rotate a key
without hunting down every copy, and custody that amounts to
"wherever the file drifted".

The options for doing better, against this project's two standing
constraints (total budget under $100; the fewer dependencies the
better):

- **Keep env vars.** Zero cost, zero control. The demo's default, not
  its answer.
- **GCP Secret Manager.** Already the deployment's managed option —
  Terraform creates the secret containers, values are added by hand,
  Cloud Run reads them at revision start (docs/deployment.md §2–3).
  Sound, and the custody is Google's: envelope encryption, IAM and
  audit are excellent and entirely someone else's computer.
- **HashiCorp Vault.** The industry default for a decade — dynamic
  secrets, policies, AppRole, audit devices. But in August 2023
  HashiCorp relicensed Vault from MPL-2.0 to the Business Source
  License: source-available, not open source, with use restrictions
  that matter precisely when a company builds on it. Self-hosting the
  free edition is still allowed, but the licence is now a thing a
  company has to have a position on.
- **OpenBao.** The Linux Foundation fork of Vault, taken from the
  last MPL-licensed release (Vault 1.14) and maintained as a
  community project under MPL-2.0. API-compatible with Vault — KV v2,
  AppRole, policies, audit devices all behave the same — with no
  licence position to take. Runs as one container, $0.

The operator's requirement was explicit: *control just like a real
company*, free and open source preferred. That points at the fork.

## Decision

Secrets resolve through a **provider seam** (`app/secrets/`), resolved
once at startup in `app.state.build_state`, before the gateway,
providers or stores are constructed:

- `EnvSecretsProvider` — today's behaviour, and the default. Selected
  whenever `OPENBAO_ADDR` is unset.
- `OpenBaoSecretsProvider` — selected only when `OPENBAO_ADDR` is
  set. It authenticates with a token (`OPENBAO_TOKEN`, the dev shape)
  or an AppRole login (`OPENBAO_ROLE_ID` + `OPENBAO_SECRET_ID`, the
  machine shape), reads **one KV v2 document** (default
  `secret/data/agentgate`, mount/path configurable), and returns its
  contents as an overlay.
- The overlay is written into the process environment by
  `apply_secrets_overlay`. **Vault wins for keys it holds; env fills
  the gaps.** Every existing call site keeps reading `os.environ` —
  the seam changes where values come from, not how they're consumed,
  which is what makes it one small module instead of a platform-wide
  refactor.
- Least privilege ships with it: `infra/openbao/agentgate-policy.hcl`
  grants the app **read-only on its own document** — no list, no
  metadata, no writes. The file audit device is part of the runbook
  (enabled by `scripts/seed-vault.sh` where it can), so every read
  leaves a record.
- Failure degrades, never crashes: unreachable vault, failed login,
  missing document, missing keys — each logs a structured warning
  event (key names only; values are never logged) and startup
  proceeds on env values. The demo's availability outranks its vault.
- **Zero new dependencies.** The client is a thin wrapper over
  `httpx`, which was already a core requirement; there is no vault
  SDK in either requirements file. The compose demo runs OpenBao
  dev-mode behind a profile, like Langfuse; the production-style
  server config lives in `infra/openbao/config.hcl`.

## Consequences

- Custody and control are the operator's: policies, audit log, and
  the unseal keys all live on infrastructure he runs, at $0, under an
  open-source licence — and the interview answer is the real Vault
  answer (KV v2, AppRole, least-privilege policy, audit device),
  because the fork kept the API.
- **Dev mode is demo-only, stated plainly.** The compose service runs
  in-memory, auto-unsealed, with a well-known root token
  (`dev-only-root-token`): anyone holding that token owns the vault.
  It exists so the demo starts in one command. It must never hold a
  real key beyond a local demo, and the seed script says so.
- **A real deployment is more than the config file.** Running
  `infra/openbao/config.hcl` for real means owning the unseal story
  (Shamir shares held by humans, or a cloud-KMS auto-unseal stanza —
  which moves part of the trust root into the KMS), durable storage
  backups, TLS, and vault upgrades. That operational weight is the
  honest price of custody; managed Secret Manager exists because
  most teams shouldn't pay it for four API keys.
- **Cloud Run's pattern stays Secret Manager.** A scale-to-zero
  service cannot host its own always-on vault, and shouldn't depend
  on one it can't reach at cold start without a fallback story. The
  deployed demo keeps the Terraform'd Secret Manager containers; the
  vault seam serves local and VM-shaped deployments, and a hosted
  vault with a stable endpoint would slot into the same seam via
  `OPENBAO_ADDR` alone.
- Rotation is startup-granular: values are read once at boot, so
  rotating a key means updating the vault and restarting the app.
  Dynamic secrets and lease renewal (the vault features that would
  remove the restart) are future work at this same seam, not built —
  the app's secrets are third-party API keys, which are static by
  nature, so the gap is smaller here than it would be for database
  credentials.
- The seam is fake-tested like every other Phase 3 seam (KV v2
  parsing, both auth shapes, overlay precedence, fallback) and has
  not been exercised against a live OpenBao server in CI; the
  compose profile plus the seed script is the live check.
