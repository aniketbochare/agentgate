"""Serving: a promoted fine-tuned model becomes a gateway route.

The serving contract is the one the whole platform already speaks: an
OpenAI-compatible chat-completions endpoint. A promoted adapter is
served under its registry model id by whichever serving stack the
operator runs — the honest options, in the order the runbook
recommends them:

1. **Self-hosted vLLM** on a rented GPU: `vllm serve <base-model>
   --enable-lora --lora-modules <model_id>=<adapter_path>`. One
   server hosts the base model plus many tenants' adapters, each
   addressed by its model id — which is why one endpoint URL serves
   every promoted model here. The compose `vllm` profile runs
   exactly this server (ADR 0014); when it is the serving stack,
   `VLLM_BASE_URL` names it and this seam falls back to that var, so
   the base-model route (`selfhosted` provider) and the promoted-
   adapter route (`finetuned` provider) point at one process. An
   explicit `FINETUNED_MODEL_BASE_URL` always wins — it is how a
   hosted endpoint (option 2) or a tenant's own server overrides the
   shared one.
2. **Hosted fine-tune serving** on the inference providers from the
   gateway's open-market routes (Fireworks and Together both host
   fine-tuned models behind the same API shape) — no GPU to operate,
   per-token pricing instead of per-hour.
3. A tenant's own endpoint, for the same reason any other route
   exists: the gateway does not care where the endpoint lives.

`install_promoted_routes` is called once at startup (app.state): for
each tenant with a *promoted* registry entry, it registers the
"finetuned" provider (built from the resolved base URL, with
`FINETUNED_API_KEY` through the secrets seam when the endpoint asks
for one) and registers the model's estimated price. Candidates and
retired models get **no route**: the registry's status is the
serving truth, and there is no second path to production.

How the promoted model takes traffic is a *canary* decision
(ADR 0014), not a route rewrite: with a canary manager wired (the
app's normal shape), install records a canary config for the tenant
at `FINETUNED_CANARY_PERCENT` (default 100 — the whole rollout,
equivalent to the original primary-swap behaviour) and leaves the
tenant's route untouched; the router splits conversations by
deterministic bucket. Lowering the percent later — the API's canary
endpoint, behind the promotion key — ramps or rolls back with no
restart. Called without a canary manager (unit tests, embedded
use), install falls back to the original behaviour: the promoted
model becomes the tenant's primary, with the tenant's existing
chain as fallback, so a serving outage degrades to the base route
instead of to silence.
"""
from __future__ import annotations

import os

from ..gateway import Route
from ..gateway.models import register_price
from ..gateway.providers import OpenAIProvider
from .registry import ModelRegistry, default_registry_path

# The serving estimate, derived in app/gateway/models.py: a 3B model
# under vLLM on a ~$0.50/hr GPU at ~3,000 tok/s blended is ≈ $0.05 per
# 1M tokens. Hosted serving bills the provider's own per-token price
# instead — the estimate is labelled either way.
FINETUNED_PRICE_PER_1M = (0.05, 0.05)
PROVIDER_NAME = "finetuned"


class ServedFinetunedProvider(OpenAIProvider):
    """An OpenAI-compatible endpoint hosting fine-tuned adapters.

    The whole provider is the OpenAI implementation with the URL and
    ledger name pointed at the serving endpoint — the same trick the
    xAI provider uses, and for the same reason: API compatibility is
    a routing asset. The API key is optional because a self-hosted
    vLLM on a private network commonly runs without one; when the
    endpoint is a hosted service, FINETUNED_API_KEY (secrets seam)
    supplies it.
    """

    name = PROVIDER_NAME

    def __init__(self, base_url: str, api_key: str = ""):
        self.URL = base_url.rstrip("/") + "/chat/completions"
        self.api_key = api_key


def _serving_base_url(env: dict) -> str:
    """Resolve the serving endpoint: an explicit
    FINETUNED_MODEL_BASE_URL wins; otherwise the platform's own vLLM
    server (VLLM_BASE_URL) — the compose `vllm` profile serves base
    model + promoted adapters from one process, so the two routes
    compose on one endpoint unless an operator separates them."""
    return (env.get("FINETUNED_MODEL_BASE_URL") or env.get("VLLM_BASE_URL") or "").strip()


def _canary_percent(env: dict) -> int | None:
    """FINETUNED_CANARY_PERCENT as an int 0..100, or None when unset
    or malformed (a malformed rollout percent must never silently
    become a rollout — None means the 100% default applies)."""
    raw = (env.get("FINETUNED_CANARY_PERCENT") or "").strip()
    if not raw:
        return None
    try:
        percent = int(raw)
    except ValueError:
        return None
    return percent if 0 <= percent <= 100 else None


def install_promoted_routes(
    gateway, registry: ModelRegistry | None = None, env: dict | None = None, canary=None
) -> list[dict]:
    """Serve each tenant's promoted model through the gateway.

    Returns the installed [{tenant, model_id, ...}] list. No serving
    endpoint (neither FINETUNED_MODEL_BASE_URL nor VLLM_BASE_URL) ->
    no installs (the pipeline still works; nothing is served). No
    promoted models -> no installs.

    With `canary` (the gateway's CanaryManager, in the app's wiring),
    each promoted tenant gets a canary config at
    FINETUNED_CANARY_PERCENT (default 100) and its route is left
    untouched — traffic shaping is the canary's job. Without one, the
    promoted model becomes the tenant's primary route directly.
    """
    env = os.environ if env is None else env
    base_url = _serving_base_url(env)
    if not base_url:
        return []
    registry = registry if registry is not None else ModelRegistry(default_registry_path(env))
    promoted = registry.tenants_with_promoted()
    if not promoted:
        return []
    if PROVIDER_NAME not in gateway.providers:
        gateway.providers[PROVIDER_NAME] = ServedFinetunedProvider(
            base_url, api_key=env.get("FINETUNED_API_KEY", "")
        )
    installed = []
    for tenant, entry in promoted:
        model_id = entry["model_id"]
        register_price(PROVIDER_NAME, model_id, *FINETUNED_PRICE_PER_1M)
        if canary is not None:
            percent = _canary_percent(env)
            if percent is None:
                existing = canary.get(tenant)
                percent = (
                    existing.percent
                    if existing is not None and existing.model_id == model_id
                    else 100
                )
            canary.set(tenant, model_id, percent, provider=PROVIDER_NAME, actor="serving-install")
            installed.append({"tenant": tenant, "model_id": model_id, "canary_percent": percent})
            continue
        existing_route = gateway.route_for(tenant)
        chain = [existing_route.primary, *existing_route.fallback]
        hop = (PROVIDER_NAME, model_id)
        if hop not in chain:
            gateway.set_route(tenant, Route(primary=hop, fallback=chain))
        installed.append({"tenant": tenant, "model_id": model_id})
    return installed
