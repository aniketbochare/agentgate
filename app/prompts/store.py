"""Prompt Library: versioned, per-tenant prompts with experiments and rollback.

This mirrors the production pattern that matters in interviews: prompts are
*data*, not code. A tenant's prompt can be edited, A/B tested and rolled back
through the API with no deploy, and the gateway resolves the right version at
request time.

Model:
  (tenant, name) -> PromptRecord
    versions:        {int -> PromptVersion(template, status)}
    active_version:  the version served by default
    history:         stack of previously-active versions (for rollback)
    experiment:      optional {version, percent} — a deterministic slice of
                     traffic (hashed on a caller-supplied bucket key) is
                     served the experiment version instead of the active one.

Statuses: draft -> active -> archived. Exactly one version is active.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

_VAR = re.compile(r"{{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*}}")


class PromptNotFound(KeyError):
    pass


@dataclass
class PromptVersion:
    version: int
    template: str
    status: str = "draft"  # draft | active | archived
    note: str = ""


@dataclass
class Experiment:
    version: int
    percent: int  # 0..100


@dataclass
class PromptRecord:
    tenant: str
    name: str
    versions: dict[int, PromptVersion] = field(default_factory=dict)
    active_version: int | None = None
    history: list[int] = field(default_factory=list)
    experiment: Experiment | None = None


@dataclass
class RenderedPrompt:
    text: str
    version: int
    via_experiment: bool


class PromptLibrary:
    def __init__(self):
        self._records: dict[tuple[str, str], PromptRecord] = {}

    # ---- CRUD -------------------------------------------------------------
    def create(self, tenant: str, name: str, template: str, note: str = "", activate: bool = True) -> PromptVersion:
        rec = self._records.setdefault((tenant, name), PromptRecord(tenant=tenant, name=name))
        version_no = (max(rec.versions) + 1) if rec.versions else 1
        version = PromptVersion(version=version_no, template=template, note=note)
        rec.versions[version_no] = version
        if activate:
            self._activate(rec, version_no)
        return version

    def get(self, tenant: str, name: str) -> PromptRecord:
        try:
            return self._records[(tenant, name)]
        except KeyError:
            raise PromptNotFound(f"no prompt '{name}' for tenant '{tenant}'") from None

    def list_prompts(self) -> list[dict]:
        return [
            {
                "tenant": rec.tenant,
                "name": rec.name,
                "active_version": rec.active_version,
                "versions": [
                    {"version": v.version, "status": v.status, "note": v.note}
                    for v in sorted(rec.versions.values(), key=lambda x: x.version)
                ],
                "experiment": (
                    {"version": rec.experiment.version, "percent": rec.experiment.percent}
                    if rec.experiment
                    else None
                ),
            }
            for rec in self._records.values()
        ]

    def purge_tenant(self, tenant: str) -> int:
        """Remove every prompt record belonging to `tenant` (tenant
        erasure, ADR 0017) — all names, all versions, experiments
        and history with them. Returns how many records were
        removed. Other tenants' records are not touched."""
        keys = [key for key in self._records if key[0] == tenant]
        for key in keys:
            del self._records[key]
        return len(keys)

    # ---- activation / rollback / experiments ------------------------------
    def _activate(self, rec: PromptRecord, version_no: int) -> None:
        if version_no not in rec.versions:
            raise PromptNotFound(f"prompt '{rec.name}' has no version {version_no}")
        if rec.active_version is not None and rec.active_version != version_no:
            rec.versions[rec.active_version].status = "archived"
            rec.history.append(rec.active_version)
        rec.versions[version_no].status = "active"
        rec.active_version = version_no

    def activate(self, tenant: str, name: str, version_no: int) -> PromptRecord:
        rec = self.get(tenant, name)
        self._activate(rec, version_no)
        return rec

    def rollback(self, tenant: str, name: str) -> PromptRecord:
        """Re-activate the previously active version."""
        rec = self.get(tenant, name)
        if not rec.history:
            raise PromptNotFound(f"prompt '{name}' for tenant '{tenant}' has no previous version to roll back to")
        target = rec.history.pop()
        # Rolling back should not itself push the current version onto history,
        # otherwise rollback would oscillate. Archive current, activate target.
        if rec.active_version is not None:
            rec.versions[rec.active_version].status = "archived"
        rec.versions[target].status = "active"
        rec.active_version = target
        return rec

    def set_experiment(self, tenant: str, name: str, version_no: int, percent: int) -> PromptRecord:
        rec = self.get(tenant, name)
        if version_no not in rec.versions:
            raise PromptNotFound(f"prompt '{name}' has no version {version_no}")
        if not 0 <= percent <= 100:
            raise ValueError("percent must be between 0 and 100")
        rec.experiment = Experiment(version=version_no, percent=percent)
        return rec

    def clear_experiment(self, tenant: str, name: str) -> PromptRecord:
        rec = self.get(tenant, name)
        rec.experiment = None
        return rec

    # ---- rendering ----------------------------------------------------------
    @staticmethod
    def _bucket(tenant: str, name: str, bucket_key: str) -> int:
        digest = hashlib.sha256(f"{tenant}:{name}:{bucket_key}".encode()).hexdigest()
        return int(digest[:8], 16) % 100

    def resolve_version(self, tenant: str, name: str, bucket_key: str | None = None) -> tuple[int, bool]:
        rec = self.get(tenant, name)
        if rec.active_version is None:
            raise PromptNotFound(f"prompt '{name}' for tenant '{tenant}' has no active version")
        if rec.experiment and bucket_key is not None:
            if self._bucket(tenant, name, bucket_key) < rec.experiment.percent:
                return rec.experiment.version, True
        return rec.active_version, False

    def render(
        self,
        tenant: str,
        name: str,
        variables: dict[str, str] | None = None,
        bucket_key: str | None = None,
    ) -> RenderedPrompt:
        rec = self.get(tenant, name)
        version_no, via_experiment = self.resolve_version(tenant, name, bucket_key)
        template = rec.versions[version_no].template
        variables = variables or {}

        def _sub(match: re.Match) -> str:
            key = match.group(1)
            if key not in variables:
                raise KeyError(f"missing template variable '{key}' for prompt '{name}'")
            return str(variables[key])

        return RenderedPrompt(text=_VAR.sub(_sub, template), version=version_no, via_experiment=via_experiment)
