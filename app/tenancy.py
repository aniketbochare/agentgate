"""Tenant identity and authorization — the credential layer (ADR 0015).

AgentGate's stores were always *structurally* tenant-scoped: prompts
keyed by (tenant, name), a vector store per tenant, a tenant field in
every cache key, a registry that raises on cross-tenant access. What
the platform did not have — until this module — was a *credential*
bound to a tenant. The tenant on a request was asserted in the body,
and the only key in the system (`AGENTGATE_API_KEY`) was a single
global operator credential. Any caller who could reach the API could
name any tenant and be served that tenant's prompts, knowledge base
and agent. Structural isolation without identity is a filing system,
not a boundary.

This module is the identity layer, deliberately small and
framework-free like the rest of the core:

Principals
----------
A request resolves to exactly one principal:

- **admin** — presents `AGENTGATE_API_KEY` (the pre-existing operator
  credential). May act for any tenant. Writes and promotion were
  already gated on this key; that does not change.
- **tenant** — presents a per-tenant key from `AGENTGATE_TENANT_KEYS`
  and is *bound* to that one tenant. It may use the conversational
  and read surface for its own tenant only.
- **anonymous** — presents no credential (or one that matches
  nothing).

`AGENTGATE_TENANT_KEYS` format (env, or the OpenBao document via the
secrets seam — it is read from the environment at request time, after
the startup overlay, exactly like `AGENTGATE_API_KEY`):

    AGENTGATE_TENANT_KEYS=acme=<key-1>,globex=<key-2>

Keys are compared in constant time (`hmac.compare_digest`), never
logged, never echoed — the same rules as every other secret here.

Enforcement and its honest limits
---------------------------------
Enforcement is **active when at least one tenant key is configured**.
While active:

- a tenant principal naming any tenant but its own is refused with
  the platform's non-disclosure policy — **404, the same response as
  "this does not exist"** — so a credential cannot be used to probe
  which tenants, prompts, models or threads exist;
- an anonymous caller naming a tenant on a tenant-scoped endpoint is
  refused (401): with tenant keys configured, tenant data is no
  longer part of the open demo surface;
- the admin principal is unaffected.

While **inactive** (no tenant keys configured — the offline-demo
default), behaviour is exactly what it was before this module
existed: tenant is a routing and isolation label, reads and the
conversational surface are open, writes sit behind the admin key
when one is set. That is a deliberate, documented posture, not an
oversight — but it means tenant isolation is only a *security*
boundary once tenant keys are configured. SECURITY.md says the same
thing in the same words.

What this module does NOT do: user accounts, scopes within a tenant,
key rotation, or rate-limit identity. Those are production concerns
(SECURITY.md lists them); the seam they would plug into is
`principal_for`.
"""
from __future__ import annotations

import hmac
import os
from dataclasses import dataclass

API_KEY_ENV = "AGENTGATE_API_KEY"
TENANT_KEYS_ENV = "AGENTGATE_TENANT_KEYS"


@dataclass(frozen=True)
class Principal:
    kind: str  # "admin" | "tenant" | "anonymous"
    tenant: str | None = None  # set iff kind == "tenant"

    @property
    def label(self) -> str:
        """The actor label privileged actions record (audit fields,
        structured logs) — a category, never a credential value."""
        if self.kind == "tenant":
            return f"tenant-key:{self.tenant}"
        if self.kind == "admin":
            return "api-key"
        return "anonymous"


class TenantDenied(Exception):
    """The principal may not act for the named tenant.

    `status` is the HTTP status the API layer should answer with:
    401 when the caller is anonymous and enforcement is active (an
    authentication problem — a credential would fix it), 404 when an
    authenticated tenant principal names another tenant
    (non-disclosure: the response must not confirm the other tenant
    or its resources exist)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def parse_tenant_keys(raw: str | None) -> dict[str, str]:
    """`acme=key1,globex=key2` -> {key: tenant}. Malformed pairs are
    skipped rather than raising: a typo in one tenant's entry must
    not take the whole API down at first request, and a skipped pair
    fails closed for that tenant (its key simply matches nothing)."""
    out: dict[str, str] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        tenant, _, key = pair.partition("=")
        tenant, key = tenant.strip(), key.strip()
        if tenant and key:
            out[key] = tenant
    return out


def tenant_keys(env: dict | None = None) -> dict[str, str]:
    env = os.environ if env is None else env
    return parse_tenant_keys(env.get(TENANT_KEYS_ENV))


def enforcement_active(env: dict | None = None) -> bool:
    """Tenant-boundary enforcement is on iff at least one per-tenant
    key is configured. See the module docstring for why the demo
    default is off — and SECURITY.md for the warning that comes
    with it."""
    return bool(tenant_keys(env))


def principal_for(authorization: str | None, env: dict | None = None) -> Principal:
    """Resolve the Authorization header to a principal.

    An unrecognized bearer token resolves to anonymous (not an
    error): whether anonymity is acceptable is the endpoint's
    decision — the admin-key gates already reject unknown tokens on
    writes, and `authorize_tenant` rejects anonymity on tenant-scoped
    endpoints while enforcement is active."""
    env = os.environ if env is None else env
    token = ""
    if authorization and authorization.startswith("Bearer "):
        token = authorization[len("Bearer ") :].strip()
    if not token:
        return Principal("anonymous")
    admin_key = env.get(API_KEY_ENV, "")
    if admin_key and hmac.compare_digest(token, admin_key):
        return Principal("admin")
    for key, tenant in tenant_keys(env).items():
        if hmac.compare_digest(token, key):
            return Principal("tenant", tenant)
    return Principal("anonymous")


def authorize_tenant(principal: Principal, tenant: str, env: dict | None = None) -> None:
    """Raise TenantDenied unless `principal` may act for `tenant`.

    The one policy function every tenant-scoped endpoint goes
    through, so the rules live in exactly one place:

    - enforcement inactive -> everyone may (demo posture, above);
    - admin -> any tenant;
    - tenant principal -> its own tenant only, else 404;
    - anonymous -> 401 while enforcement is active.
    """
    if not enforcement_active(env):
        return
    if principal.kind == "admin":
        return
    if principal.kind == "tenant":
        if principal.tenant == tenant:
            return
        raise TenantDenied(404, "not found for this tenant")
    raise TenantDenied(401, "a tenant or admin credential is required for tenant-scoped endpoints")
