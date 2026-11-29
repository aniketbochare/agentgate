"""The model registry: which fine-tuned models exist, what data made
them, what the eval gate said, and who promoted them.

A JSON file, written atomically (temp file + rename), because the
registry is the pipeline's audit trail — a half-written audit trail is
worse than none. Structure:

    {"tenants": {tenant: {model_id: entry}}}

Tenant scoping is enforced here, in the class every caller must go
through — not by convention at the call sites:

- Every method takes the tenant and only ever touches that tenant's
  entries. Asking for a model id that exists under *another* tenant
  raises `TenantAccessError`; the API layer maps that to 404, so the
  existence of another tenant's model is not even confirmable from
  outside.
- The same model id under two tenants is two independent entries.

Lifecycle: `candidate` -> (eval recorded) -> `promoted` | `retired`.
Promotion is the privileged step and the registry makes it
un-bypassable: `promote()` requires a non-empty actor, a recorded
eval, and a *passing* gate result — there is no flag, parameter or
second method that skips the gate. Every transition appends to the
entry's `history` with actor + timestamp; promotion additionally
stamps `promoted_by` / `promoted_at` on the entry itself, because
"who put this model in front of customers, and when" is the question
an incident review asks first.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path


class RegistryError(Exception):
    """Base class for registry failures."""


class TenantAccessError(RegistryError):
    """The model id exists, but under a different tenant."""


class PromotionBlocked(RegistryError):
    """Promotion was attempted without its preconditions (actor,
    recorded eval, passing gate). Raised, never warned-and-continued:
    the gate is a gate."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_registry_path(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    configured = (env.get("FINETUNING_REGISTRY_PATH") or "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent.parent.parent / "data" / "finetuning" / "registry.json"


class ModelRegistry:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._data: dict = {"tenants": {}}
        if self.path.is_file():
            self._data = json.loads(self.path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    # ------------------------------------------------------------------
    # Tenant-scoped lookup — the isolation core
    # ------------------------------------------------------------------
    def _entry(self, tenant: str, model_id: str) -> dict:
        tenants = self._data["tenants"]
        entry = tenants.get(tenant, {}).get(model_id)
        if entry is not None:
            return entry
        if any(model_id in entries for t, entries in tenants.items() if t != tenant):
            raise TenantAccessError(
                f"model '{model_id}' does not belong to tenant '{tenant}'"
            )
        raise KeyError(f"no model '{model_id}' registered for tenant '{tenant}'")

    def get(self, tenant: str, model_id: str) -> dict:
        return json.loads(json.dumps(self._entry(tenant, model_id)))  # defensive copy

    def list(self, tenant: str) -> list[dict]:
        entries = self._data["tenants"].get(tenant, {})
        return [json.loads(json.dumps(e)) for e in entries.values()]

    def tenants_with_promoted(self) -> list[tuple[str, dict]]:
        """(tenant, entry) pairs for every promoted model — the serving
        seam's input. Cross-tenant by design: this is the platform
        operator's view, never exposed through the tenant-facing API."""
        out = []
        for tenant, entries in self._data["tenants"].items():
            for entry in entries.values():
                if entry["status"] == "promoted":
                    out.append((tenant, json.loads(json.dumps(entry))))
        return out

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def register(
        self,
        tenant: str,
        model_id: str,
        *,
        base_model: str,
        adapter_uri: str,
        dataset_hash: str,
        actor: str,
    ) -> dict:
        tenants = self._data["tenants"].setdefault(tenant, {})
        if model_id in tenants:
            raise RegistryError(f"model '{model_id}' is already registered for tenant '{tenant}'")
        entry = {
            "model_id": model_id,
            "tenant": tenant,
            "base_model": base_model,
            "adapter_uri": adapter_uri,
            "dataset_hash": dataset_hash,
            "status": "candidate",
            "eval": None,
            "created_at": _now(),
            "updated_at": _now(),
            "promoted_by": None,
            "promoted_at": None,
            "retired_at": None,
            "history": [{"event": "registered", "at": _now(), "actor": actor, "detail": base_model}],
        }
        tenants[model_id] = entry
        self._save()
        return self.get(tenant, model_id)

    def record_eval(
        self,
        tenant: str,
        model_id: str,
        *,
        base_scores: dict,
        candidate_scores: dict,
        deltas: dict,
        passed: bool,
        actor: str,
    ) -> dict:
        entry = self._entry(tenant, model_id)
        if entry["status"] != "candidate":
            raise RegistryError(
                f"model '{model_id}' is {entry['status']}; only candidates can be evaluated"
            )
        entry["eval"] = {
            "base_scores": base_scores,
            "candidate_scores": candidate_scores,
            "deltas": deltas,
            "passed": bool(passed),
            "evaluated_at": _now(),
            "evaluated_by": actor,
        }
        entry["updated_at"] = _now()
        entry["history"].append(
            {
                "event": "eval_recorded",
                "at": _now(),
                "actor": actor,
                "detail": "gate passed" if passed else "gate FAILED",
            }
        )
        self._save()
        return self.get(tenant, model_id)

    def promote(self, tenant: str, model_id: str, *, actor: str) -> dict:
        """The privileged step. Preconditions, all enforced here so no
        caller can bypass them: an identified actor, status candidate,
        a recorded eval, and a passing gate."""
        if not actor or not actor.strip():
            raise PromotionBlocked("promotion requires an identified actor")
        entry = self._entry(tenant, model_id)
        if entry["status"] != "candidate":
            raise PromotionBlocked(
                f"model '{model_id}' is {entry['status']}; only candidates can be promoted"
            )
        if entry["eval"] is None:
            raise PromotionBlocked(f"model '{model_id}' has no recorded eval; run the eval gate first")
        if not entry["eval"]["passed"]:
            raise PromotionBlocked(
                f"model '{model_id}' failed the eval gate; a regressed model cannot be promoted"
            )
        entry["status"] = "promoted"
        entry["promoted_by"] = actor
        entry["promoted_at"] = _now()
        entry["updated_at"] = _now()
        entry["history"].append(
            {"event": "promoted", "at": _now(), "actor": actor, "detail": "eval gate passed"}
        )
        self._save()
        return self.get(tenant, model_id)

    def purge_tenant(self, tenant: str, *, actor: str) -> dict:
        """Remove the tenant's entire registry section (tenant
        erasure, ADR 0017): every model entry, its eval record and
        its history go, and the file is saved without them. Returns
        counts and the removed model ids — metadata for the
        erasure report the operator sees; the durable erasure audit
        record keeps counts only (see app/erasure.py). The actor is
        required for symmetry with every other privileged registry
        operation, even though the audit record it feeds lives
        outside this file."""
        if not actor or not actor.strip():
            raise RegistryError("tenant purge requires an identified actor")
        entries = self._data["tenants"].pop(tenant, {})
        if entries:
            self._save()
        return {"models_removed": len(entries), "model_ids": sorted(entries)}

    def retire(self, tenant: str, model_id: str, *, actor: str) -> dict:
        entry = self._entry(tenant, model_id)
        if entry["status"] == "retired":
            raise RegistryError(f"model '{model_id}' is already retired")
        entry["status"] = "retired"
        entry["retired_at"] = _now()
        entry["updated_at"] = _now()
        entry["history"].append({"event": "retired", "at": _now(), "actor": actor, "detail": ""})
        self._save()
        return self.get(tenant, model_id)
