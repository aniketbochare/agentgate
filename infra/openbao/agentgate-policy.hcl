# AgentGate application policy — least privilege (ADR 0008).
#
# Applied by scripts/seed-vault.sh as the policy named "agentgate";
# attach it to the AppRole (or token) the app authenticates with.
#
# The app reads exactly one KV v2 document at startup, so the policy
# grants read on exactly that document — the bare path (the document
# itself) and anything under it (a future per-key split). KV v2 serves
# reads from the `data/` prefix, which is why these paths live there.
#
# Deliberately NOT granted:
# - no "list" anywhere — the app must never enumerate the vault;
# - no read on secret/metadata/* — version history is operator
#   surface, not app surface;
# - no create/update/delete — the app consumes secrets; humans and
#   provisioning tooling (with their own, separate policies) write
#   them. A compromised app token can leak the app's own keys, which
#   is bad enough; it cannot rewrite or destroy them, and it cannot
#   touch anything else in the vault.

path "secret/data/agentgate" {
  capabilities = ["read"]
}

path "secret/data/agentgate/*" {
  capabilities = ["read"]
}
