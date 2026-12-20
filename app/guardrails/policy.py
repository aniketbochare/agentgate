"""Per-tenant guardrail policy packs (ADR 0022).

A pack is a named, frozen rule configuration: the input character
budget, an action per PII rule on each side of the model, whether the
system-prompt-leak rule blocks, and a tenant term denylist for
outputs. Rule ids never change (ADR 0005's contract) — a pack only
changes what each rule *does*.

Floors a pack cannot lower:

- The `prompt_injection.*` rules block in every pack. They are not
  even fields here: there is nothing to configure.
- `pii.ssn` and `pii.credit_card` may be `redact` or `block`, never
  `off`, on both sides.

Configuration, following the budgets / tenant-keys pattern:

- `AGENTGATE_TENANT_POLICIES=acme=strict,globex=bank` assigns packs.
  Unassigned tenants get `standard`.
- `AGENTGATE_POLICY_PACKS_PATH` names a JSON file of custom packs:

      {"bank": {"extends": "strict",
                "blocked_terms": ["guaranteed returns"]}}

  Invalid packs are skipped with a structured log event, never fatal;
  a tenant assigned to an unknown pack falls back to `standard` with a
  warning — no weaker than the screen was before packs existed.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace

from ..observability import log_event

POLICIES_ENV = "AGENTGATE_TENANT_POLICIES"
PACKS_PATH_ENV = "AGENTGATE_POLICY_PACKS_PATH"
DEFAULT_PACK = "standard"

ACTIONS = ("block", "redact", "off")
PII_RULES = ("pii.ssn", "pii.credit_card", "pii.email", "pii.phone")
FLOOR_PII_RULES = frozenset({"pii.ssn", "pii.credit_card"})


class PolicyPackError(ValueError):
    """A custom pack failed validation; the message names the field."""


@dataclass(frozen=True)
class PolicyPack:
    name: str
    # None = the screen's own configured budget (GuardrailScreen's
    # max_input_chars), which is how `standard` reproduces the
    # pre-pack behaviour exactly, including test-configured budgets.
    max_input_chars: int | None = None
    input_pii: dict[str, str] = field(default_factory=dict)
    output_pii: dict[str, str] = field(default_factory=dict)
    system_prompt_leak: str = "block"  # "block" | "off"
    blocked_terms: tuple[str, ...] = ()

    def input_action(self, rule_id: str) -> str:
        return self.input_pii.get(rule_id, "off")

    def output_action(self, rule_id: str) -> str:
        return self.output_pii.get(rule_id, "off")

    def describe(self) -> dict:
        return {
            "name": self.name,
            "max_input_chars": self.max_input_chars,
            "input_pii": dict(self.input_pii),
            "output_pii": dict(self.output_pii),
            "system_prompt_leak": self.system_prompt_leak,
            # Count only: terms can be commercially sensitive (a
            # competitor list), and stats are readable by the tenant.
            "blocked_terms": len(self.blocked_terms),
        }


BUILTIN_PACKS: dict[str, PolicyPack] = {
    "standard": PolicyPack(
        name="standard",
        max_input_chars=None,
        input_pii={"pii.ssn": "redact", "pii.credit_card": "redact", "pii.email": "off", "pii.phone": "off"},
        output_pii={"pii.ssn": "redact", "pii.credit_card": "redact", "pii.email": "off", "pii.phone": "off"},
    ),
    "strict": PolicyPack(
        name="strict",
        max_input_chars=4000,
        input_pii={"pii.ssn": "block", "pii.credit_card": "block", "pii.email": "redact", "pii.phone": "redact"},
        output_pii={"pii.ssn": "block", "pii.credit_card": "block", "pii.email": "redact", "pii.phone": "redact"},
    ),
    "lenient": PolicyPack(
        name="lenient",
        max_input_chars=16000,
        input_pii={"pii.ssn": "redact", "pii.credit_card": "redact", "pii.email": "off", "pii.phone": "off"},
        output_pii={"pii.ssn": "redact", "pii.credit_card": "redact", "pii.email": "off", "pii.phone": "off"},
    ),
}


def _validate_pii_map(side: str, value, base: dict[str, str]) -> dict[str, str]:
    if not isinstance(value, dict):
        raise PolicyPackError(f"{side} must be an object of rule id -> action")
    out = dict(base)
    for rule_id, action in value.items():
        if rule_id not in PII_RULES:
            raise PolicyPackError(f"{side}: unknown rule '{rule_id}'")
        if action not in ACTIONS:
            raise PolicyPackError(f"{side}.{rule_id}: action must be one of {ACTIONS}")
        if rule_id in FLOOR_PII_RULES and action == "off":
            raise PolicyPackError(f"{side}.{rule_id}: cannot be 'off' (floor rule)")
        out[rule_id] = action
    return out


def build_custom_pack(name: str, spec: dict, packs: dict[str, PolicyPack]) -> PolicyPack:
    """Validate one custom pack spec against an existing base pack."""
    if not isinstance(spec, dict):
        raise PolicyPackError("pack spec must be an object")
    allowed = {"extends", "max_input_chars", "input_pii", "output_pii", "system_prompt_leak", "blocked_terms"}
    unknown = set(spec) - allowed
    if unknown:
        # Includes any attempt to configure prompt_injection rules.
        raise PolicyPackError(f"unknown field(s): {sorted(unknown)}")
    base_name = spec.get("extends", DEFAULT_PACK)
    base = packs.get(base_name)
    if base is None:
        raise PolicyPackError(f"extends unknown pack '{base_name}'")
    pack = replace(base, name=name)
    if "max_input_chars" in spec:
        limit = spec["max_input_chars"]
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise PolicyPackError("max_input_chars must be a positive integer")
        pack = replace(pack, max_input_chars=limit)
    if "input_pii" in spec:
        pack = replace(pack, input_pii=_validate_pii_map("input_pii", spec["input_pii"], pack.input_pii))
    if "output_pii" in spec:
        pack = replace(pack, output_pii=_validate_pii_map("output_pii", spec["output_pii"], pack.output_pii))
    if "system_prompt_leak" in spec:
        if spec["system_prompt_leak"] not in ("block", "off"):
            raise PolicyPackError("system_prompt_leak must be 'block' or 'off'")
        pack = replace(pack, system_prompt_leak=spec["system_prompt_leak"])
    if "blocked_terms" in spec:
        terms = spec["blocked_terms"]
        if not isinstance(terms, list) or not all(isinstance(t, str) and t.strip() for t in terms):
            raise PolicyPackError("blocked_terms must be a list of non-empty strings")
        pack = replace(pack, blocked_terms=tuple(t.strip() for t in terms))
    return pack


def load_custom_packs(specs: dict, base: dict[str, PolicyPack] | None = None) -> dict[str, PolicyPack]:
    """Built-ins plus every valid custom pack. A custom pack may extend
    another custom pack defined earlier in the file. Invalid packs are
    logged and skipped; built-in names cannot be redefined."""
    packs = dict(base or BUILTIN_PACKS)
    if not isinstance(specs, dict):
        log_event("policy_pack_invalid", pack="*", reason="packs file must be a JSON object")
        return packs
    for name, spec in specs.items():
        if name in BUILTIN_PACKS:
            log_event("policy_pack_invalid", pack=name, reason="cannot redefine a built-in pack")
            continue
        try:
            packs[name] = build_custom_pack(name, spec, packs)
        except PolicyPackError as exc:
            log_event("policy_pack_invalid", pack=name, reason=str(exc))
    return packs


def parse_tenant_policies(raw: str | None) -> dict[str, str]:
    """`acme=strict,globex=bank` -> {tenant: pack}. Malformed pairs are
    skipped (same posture as parse_tenant_budgets)."""
    out: dict[str, str] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        tenant, _, pack = pair.partition("=")
        tenant, pack = tenant.strip(), pack.strip()
        if tenant and pack:
            out[tenant] = pack
    return out


class PolicyRegistry:
    """Resolves a tenant to its pack. Immutable after construction:
    packs are config, changed by restart (like budgets)."""

    def __init__(self, packs: dict[str, PolicyPack] | None = None, assignments: dict[str, str] | None = None):
        self.packs = dict(packs or BUILTIN_PACKS)
        self.assignments: dict[str, str] = {}
        for tenant, pack_name in (assignments or {}).items():
            if pack_name in self.packs:
                self.assignments[tenant] = pack_name
            else:
                log_event(
                    "tenant_policy_unknown_pack",
                    tenant=tenant,
                    pack=pack_name,
                    fallback=DEFAULT_PACK,
                )

    def for_tenant(self, tenant: str | None) -> PolicyPack:
        if tenant is None:
            return self.packs[DEFAULT_PACK]
        return self.packs[self.assignments.get(tenant, DEFAULT_PACK)]

    def pack_name(self, tenant: str | None) -> str:
        return self.for_tenant(tenant).name


def build_policy_registry(env: dict | None = None) -> PolicyRegistry:
    env = os.environ if env is None else env
    packs = dict(BUILTIN_PACKS)
    path = (env.get(PACKS_PATH_ENV) or "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                specs = json.load(fh)
        except (OSError, ValueError) as exc:
            log_event("policy_pack_invalid", pack="*", reason=f"cannot read {PACKS_PATH_ENV}: {exc}")
        else:
            packs = load_custom_packs(specs)
    registry = PolicyRegistry(packs, parse_tenant_policies(env.get(POLICIES_ENV)))
    if registry.assignments:
        log_event(
            "tenant_policies_active",
            policies={t: registry.assignments[t] for t in sorted(registry.assignments)},
            detail=f"{POLICIES_ENV} is set: listed tenants use non-default guardrail packs.",
        )
    return registry
