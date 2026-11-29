"""Fine-tuning as a platform capability.

The layer an AI platform owns around fine-tuning — never the model
research itself:

    resolved conversations
      -> dataset.py    curation: guardrail-screened, PII-redacted,
                       deduped, deterministically split, hashed
      -> train.py      one managed LoRA/QLoRA job: config in,
                       adapter + manifest out
      -> gate.py       base-vs-adapter comparison on the golden set,
                       scored by the eval harness, decided by a stated
                       regression threshold
      -> registry.py   the audit trail: data hash, eval scores,
                       status, and who promoted what, when —
                       tenant-scoped, gate enforced in code
      -> serving.py    a promoted adapter becomes a gateway route at
                       the bottom of the cost ladder, where simple
                       high-volume intents belong

ADR 0010 records why it is shaped this way — including when
fine-tuning is the wrong tool and RAG or a prompt change is the right
one.
"""
from .dataset import DatasetResult, build_dataset, records_from_golden, write_dataset
from .gate import GateResult, GateThresholds, compare_scorecards, evaluate_and_record
from .registry import (
    ModelRegistry,
    PromotionBlocked,
    RegistryError,
    TenantAccessError,
    default_registry_path,
)
from .train import TrainConfig, dry_run, load_jsonl
from .train import train as run_training

__all__ = [
    "DatasetResult",
    "GateResult",
    "GateThresholds",
    "ModelRegistry",
    "PromotionBlocked",
    "RegistryError",
    "TenantAccessError",
    "TrainConfig",
    "build_dataset",
    "compare_scorecards",
    "default_registry_path",
    "dry_run",
    "evaluate_and_record",
    "load_jsonl",
    "records_from_golden",
    "run_training",
    "write_dataset",
]
