# AgentGate — production-style OpenBao server configuration.
#
# This file is the shape a real deployment runs. It is NOT used by the
# local demo: docker-compose starts OpenBao with `bao server -dev`
# (in-memory, auto-unsealed, well-known root token) because a demo
# vault that needs an unseal ceremony before the talk starts is a
# demo that fails in the room. ADR 0008 records the trade-off.
#
# Run it for real with:
#   bao server -config=infra/openbao/config.hcl
# then `bao operator init`, and store the unseal keys / root token
# with the same care as the secrets themselves.

ui = true

api_addr     = "https://bao.internal.example:8200"
cluster_addr = "https://bao.internal.example:8201"

# File storage: durable, single-node, boring. A multi-node deployment
# swaps this for the integrated Raft storage ("raft" stanza) — the
# policy, auth and audit configuration above the storage layer does
# not change.
storage "file" {
  path = "/openbao/data"
}

listener "tcp" {
  address = "0.0.0.0:8200"

  # TLS placeholder. `tls_disable` is set so the file parses and runs
  # behind a TLS-terminating load balancer, which is the shape this
  # demo documents. For direct exposure, remove it and set:
  #
  #   tls_cert_file = "/openbao/tls/bao.crt"
  #   tls_key_file  = "/openbao/tls/bao.key"
  #
  # Never expose a plaintext listener beyond a trusted network: the
  # vault's tokens and the secrets they unlock cross this socket.
  tls_disable = true
}

# Unseal. The default is Shamir: `bao operator init` prints N key
# shares, M of which unseal the vault after every restart — a human
# process, on purpose. Production deployments usually replace the
# ceremony with cloud-KMS auto-unseal so restarts are unattended;
# that is a stanza here, not a code change, e.g.:
#
#   seal "gcpckms" {
#     project    = "<PROJECT_ID>"
#     region     = "us-central1"
#     key_ring   = "openbao"
#     crypto_key = "unseal"
#   }
#
# (AWS KMS: seal "awskms" { region, kms_key_id } — same shape.)
# What auto-unseal changes: the KMS becomes part of the trust root,
# so its key policy needs the same review as the vault policies in
# this directory.
