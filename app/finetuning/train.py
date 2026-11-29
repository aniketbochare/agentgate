"""The managed training job: one LoRA/QLoRA run, config-driven,
manifest out.

    python -m app.finetuning.train --dataset data/finetuning/acme --dry-run
    python -m app.finetuning.train --dataset data/finetuning/acme \
        --output-dir data/finetuning/adapters/acme-v1

What this is and is not, stated plainly (ADR 0010): this is the
*platform's* training job — the same shape whatever base model or
dataset a tenant brings. It is not model research. The choices that
matter operationally are config, not code: base model, LoRA rank,
quantization, epochs, learning rate.

Two modes:

- `--dry-run` validates the config and the dataset (every row parses,
  every row has the message shape the trainer consumes), hashes the
  dataset, and writes a manifest with `"trained": false`. It never
  claims a training happened. This is the mode CI and this repo's
  tests exercise — the sandbox has no GPU and the training stack is
  an optional extra.
- A real run lazily imports torch / transformers / PEFT / TRL /
  bitsandbytes (requirements-optional.txt), fine-tunes on the dataset
  builder's `train.jsonl`, and writes the adapter plus a manifest with
  `"trained": true`, the wall-clock duration and the config used. On
  a free Colab T4 the reference configuration (Qwen2.5-3B, QLoRA,
  3 epochs over a few hundred resolutions) is a well-under-an-hour
  run; on a rented L4 it is a few dollars at most. If the optional
  stack is not installed, the run refuses with the install command —
  it does not fall back to pretending.

Base model choice: Qwen2.5-3B-Instruct. A 3B instruct model is the
largest class that QLoRA-trains comfortably on a free-tier GPU, it is
genuinely good at short, grounded support answers (the workload), and
its licence permits the use. Llama-3.2-3B-Instruct is the drop-in
alternative (`--base-model`) where a tenant's licence review prefers
it; the job is identical either way, which is rather the point.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_BASE_MODEL = "Qwen/Qwen2.5-3B-Instruct"


@dataclass
class TrainConfig:
    base_model: str = DEFAULT_BASE_MODEL
    lora_rank: int = 16
    lora_alpha: int = 32
    epochs: float = 3.0
    learning_rate: float = 2e-4
    quantization: str = "4bit"  # "4bit" = QLoRA; "none" = full LoRA in bf16
    max_seq_len: int = 1024
    output_dir: str = "data/finetuning/adapters/model-v1"

    def validate(self) -> None:
        problems = []
        if not self.base_model.strip():
            problems.append("base_model must not be empty")
        if not 1 <= self.lora_rank <= 256:
            problems.append(f"lora_rank must be in [1, 256], got {self.lora_rank}")
        if self.lora_alpha <= 0:
            problems.append(f"lora_alpha must be positive, got {self.lora_alpha}")
        if not 0 < self.epochs <= 20:
            problems.append(f"epochs must be in (0, 20], got {self.epochs}")
        if not 0 < self.learning_rate < 1:
            problems.append(f"learning_rate must be in (0, 1), got {self.learning_rate}")
        if self.quantization not in ("4bit", "none"):
            problems.append(f"quantization must be '4bit' or 'none', got {self.quantization!r}")
        if not 128 <= self.max_seq_len <= 8192:
            problems.append(f"max_seq_len must be in [128, 8192], got {self.max_seq_len}")
        if problems:
            raise ValueError("invalid training config: " + "; ".join(problems))


def load_jsonl(path: str | Path) -> list[dict]:
    """Load and validate a dataset file in the builder's JSONL shape."""
    rows = []
    for lineno, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        messages = row.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ValueError(f"{path}:{lineno}: row has no messages list")
        roles = [m.get("role") for m in messages]
        if "user" not in roles or "assistant" not in roles:
            raise ValueError(f"{path}:{lineno}: messages must include a user and an assistant turn")
        for m in messages:
            if not isinstance(m.get("content"), str) or not m["content"]:
                raise ValueError(f"{path}:{lineno}: every message needs non-empty string content")
        rows.append(row)
    if not rows:
        raise ValueError(f"{path}: dataset is empty")
    return rows


def _dataset_hash(rows: list[dict]) -> str:
    canonical = json.dumps(rows, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def dry_run(config: TrainConfig, dataset_path: str | Path) -> dict:
    """Validate config + data, write nothing but the returned manifest.
    `trained` is False and the manifest says why — a dry run that
    reported success would be a lie with a file extension."""
    config.validate()
    rows = load_jsonl(dataset_path)
    return {
        "mode": "dry-run",
        "trained": False,
        "note": "config and dataset validated; no training performed (dry run)",
        "base_model": config.base_model,
        "config": asdict(config),
        "dataset_path": str(dataset_path),
        "dataset_records": len(rows),
        "dataset_hash": _dataset_hash(rows),
    }


def train(config: TrainConfig, dataset_path: str | Path) -> dict:
    """The real run. Requires the optional training stack and, for the
    reference configuration, a GPU. Refuses honestly when either is
    missing — see the module docstring."""
    config.validate()
    rows = load_jsonl(dataset_path)
    try:
        import torch
        from datasets import Dataset
        from peft import LoraConfig
        from transformers import (
            AutoModelForCausalLM,
            AutoTokenizer,
            BitsAndBytesConfig,
        )
        from trl import SFTConfig, SFTTrainer
    except ImportError as exc:
        raise RuntimeError(
            "the fine-tuning stack is not installed (optional extra). Install it with: "
            "pip install -r requirements-optional.txt  — and run on a machine with a GPU. "
            "Until then, --dry-run validates config and data."
        ) from exc
    if not torch.cuda.is_available():
        raise RuntimeError(
            "no CUDA GPU is visible; the reference QLoRA configuration needs one "
            "(a free Colab T4 is enough). Refusing to start a CPU run that would "
            "take days and call it a training job."
        )

    started = time.time()
    quant_config = None
    if config.quantization == "4bit":
        quant_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.bfloat16,
        )
    tokenizer = AutoTokenizer.from_pretrained(config.base_model)
    model = AutoModelForCausalLM.from_pretrained(
        config.base_model,
        quantization_config=quant_config,
        torch_dtype=torch.bfloat16,
        device_map="auto",
    )

    def to_text(row: dict) -> dict:
        return {"text": tokenizer.apply_chat_template(row["messages"], tokenize=False)}

    dataset = Dataset.from_list([to_text(r) for r in rows])
    peft_config = LoraConfig(
        r=config.lora_rank,
        lora_alpha=config.lora_alpha,
        lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        task_type="CAUSAL_LM",
    )
    trainer = SFTTrainer(
        model=model,
        args=SFTConfig(
            output_dir=config.output_dir,
            num_train_epochs=config.epochs,
            learning_rate=config.learning_rate,
            per_device_train_batch_size=4,
            gradient_accumulation_steps=4,
            logging_steps=10,
            save_strategy="no",
            report_to=[],
            max_length=config.max_seq_len,
        ),
        train_dataset=dataset,
        peft_config=peft_config,
    )
    trainer.train()
    out = Path(config.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    trainer.save_model(str(out))
    tokenizer.save_pretrained(str(out))
    manifest = {
        "mode": "train",
        "trained": True,
        "base_model": config.base_model,
        "config": asdict(config),
        "dataset_path": str(dataset_path),
        "dataset_records": len(rows),
        "dataset_hash": _dataset_hash(rows),
        "adapter_path": str(out),
        "duration_seconds": round(time.time() - started, 1),
    }
    (out / "training_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentGate fine-tuning job (LoRA/QLoRA)")
    parser.add_argument("--dataset", required=True, help="path to train.jsonl from the dataset builder")
    parser.add_argument("--output-dir", default=TrainConfig.output_dir)
    parser.add_argument("--base-model", default=DEFAULT_BASE_MODEL)
    parser.add_argument("--lora-rank", type=int, default=TrainConfig.lora_rank)
    parser.add_argument("--lora-alpha", type=int, default=TrainConfig.lora_alpha)
    parser.add_argument("--epochs", type=float, default=TrainConfig.epochs)
    parser.add_argument("--learning-rate", type=float, default=TrainConfig.learning_rate)
    parser.add_argument("--quantization", default=TrainConfig.quantization, choices=["4bit", "none"])
    parser.add_argument("--dry-run", action="store_true", help="validate config + data only; never trains")
    args = parser.parse_args(argv)
    config = TrainConfig(
        base_model=args.base_model,
        lora_rank=args.lora_rank,
        lora_alpha=args.lora_alpha,
        epochs=args.epochs,
        learning_rate=args.learning_rate,
        quantization=args.quantization,
        output_dir=args.output_dir,
    )
    try:
        manifest = dry_run(config, args.dataset) if args.dry_run else train(config, args.dataset)
    except (ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
