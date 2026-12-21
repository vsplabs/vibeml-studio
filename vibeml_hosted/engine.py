"""Adapter to the existing vsptrainagents engine — audit/split/plan + runners.

Training itself is NOT reimplemented: real runs call RemoteTrainingJob from
vsptrainagents.jobs; mock runs call the same class with a FakeTransport
(the exact pattern in model-train-agent/tests/test_jobs.py), so the whole
lifecycle (stage -> install -> spawn -> poll -> auto-pause) is exercised
with zero GPU spend.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from vibeml_hosted.config import Config
from vibeml_hosted.credits import gpu_cost_cents

_engine_ready = False


def ensure_engine(cfg: Config) -> bool:
    global _engine_ready
    if _engine_ready:
        return True
    path = str(cfg.engine_path)
    if Path(path).is_dir() and path not in sys.path:
        sys.path.insert(0, path)
    try:
        import vsptrainagents.jobs  # noqa: F401

        _engine_ready = True
        return True
    except Exception:  # noqa: BLE001
        return False


def engine_available(cfg: Config) -> bool:
    return ensure_engine(cfg)


def clean_audit_split(cfg: Config, raw_path: Path, work_dir: Path, *,
                      text_col: str | None = None, label_col: str | None = None,
                      instruction_col: str | None = None) -> dict[str, Any]:
    """Convert -> clean -> audit -> group-safe split reusing vsptrainagents."""
    if not ensure_engine(cfg):
        raise RuntimeError(
            f"vsptrainagents engine not found at {cfg.engine_path}; "
            "set VSP_ENGINE_PATH to the model-train-agent checkout"
        )
    from vsptrainagents.datasets.audit import audit_jsonl, split_jsonl
    from vsptrainagents.datasets.clean import clean_jsonl
    from vsptrainagents.datasets.convert import convert_file

    work_dir.mkdir(parents=True, exist_ok=True)
    converted = work_dir / "converted.jsonl"
    convert_report = convert_file(
        raw_path, converted, text_col=text_col, label_col=label_col,
        instruction_col=instruction_col,
    )
    cleaned = work_dir / "cleaned.jsonl"
    # One-word classification answers are legitimate targets, not filler, and
    # answer-dedupe (a persona-cleaning heuristic) would collapse every
    # class to a handful of samples — dedupe exact conversations only.
    clean_kwargs = (
        {"min_2turn_answer": 0, "dedupe_by": "exact"}
        if convert_report.get("mode") == "classification"
        else {}
    )
    clean_report = clean_jsonl(converted, cleaned, **clean_kwargs)
    if clean_report.get("output_samples", 0) < 1:
        raise ValueError(f"dataset has no usable ChatML samples after cleaning: {clean_report}")
    audit = audit_jsonl(cleaned, label_key="label")
    train_path, eval_path, split_report = work_dir / "train.jsonl", None, {}
    try:
        report = split_jsonl(cleaned, train_path, work_dir / "eval.jsonl",
                             report_path=work_dir / "split_report.json",
                             label_key="label" if convert_report.get("mode") == "classification" else None)
        eval_path = Path(report["test_path"])
        split_report = report
    except ValueError as exc:  # tiny/single-group sets: train on all, no eval gate
        split_report = {"split_error": str(exc), "train_samples": clean_report["output_samples"]}
        train_path = cleaned
    return {
        "convert": convert_report,
        "clean_report": clean_report,
        "audit": audit,
        "split": split_report,
        "samples": int(clean_report["output_samples"]),
        "train_path": str(train_path),
        "eval_path": str(eval_path) if eval_path else None,
    }


def plan_run(cfg: Config, *, name: str, train_path: str, eval_path: str | None,
             samples: int, base_model: str, epochs: int, gpu: str, quantize: str,
             lr: float = 0.0002) -> dict[str, Any]:
    if not ensure_engine(cfg):
        raise RuntimeError("vsptrainagents engine not available")
    from vsptrainagents.trainers.planner import TrainingSpec, plan_training

    spec = TrainingSpec(
        name=name, dataset=train_path, eval_dataset=eval_path, dataset_samples=samples,
        base_model=base_model, epochs=epochs, learning_rate=lr, gpu=gpu, quantize=quantize,
        backend="jarvis", auto_pause=True,
    )
    plan = plan_training(spec)
    return {
        "gpu": plan.gpu,
        "estimated_minutes": plan.minutes,
        "cost_inr": plan.cost_inr,
        "estimated_cost_cents": gpu_cost_cents(plan.minutes, plan.gpu, cfg),
        "reasons": plan.reasons,
    }


def org_repo(cfg: Config, model_name: str) -> str:
    safe = "".join(c if c.isalnum() or c in "._-" else "-" for c in model_name).strip("-") or "model"
    return f"{cfg.hf_org_namespace}/{safe}"


def parse_markers(log_tail: str) -> dict[str, Any]:
    """Contract strings from vsptrainagents.trainers.persona."""
    epochs, eval_gate = [], None
    for line in (log_tail or "").splitlines():
        if "=== TRAIN_EPOCH" in line:
            epochs.append(line.split(":", 1)[-1].strip())
        elif "=== EVAL_GATE" in line:
            eval_gate = line.split(":", 1)[-1].strip()
    return {
        "train_start": "=== TRAIN_START" in log_tail,
        "epochs": epochs,
        "eval_gate": eval_gate,
        "success": "=== TRAIN_SUCCESS" in log_tail,
        "failed": "=== TRAIN_FAILED" in log_tail,
    }


class FakeTransport:
    """In-memory transport for dry-runs (mirrors tests/test_jobs.py FakeTransport).

    The trainer process is replaced by canned persona-contract markers and a
    dummy artifact tree on download(), but RemoteTrainingJob drives every step.
    """

    def __init__(self, cfg: Config, *, fail: bool = False, epochs: int = 3) -> None:
        self.cfg, self.fail, self.epochs = cfg, fail, epochs
        self.files: dict[str, str] = {}
        self.calls: list[str] = []
        self.paused = False
        self.created_instance = False

    def active_instance(self):
        return None if not self.created_instance else {"machine_id": "mock-1", "status": "Running"}

    def create(self, gpu: str, name: str = "trainer", hdd: int = 50):
        self.calls.append(f"create:{gpu}:{name}")
        self.created_instance = True
        return {"machine_id": "mock-1", "host": "mock.local"}

    def ensure_dir(self, path: str) -> None:
        self.calls.append(f"mkdir:{path}")

    def upload(self, local_path, remote_path: str) -> bool:
        self.calls.append(f"upload:{remote_path}")
        return Path(local_path).exists() or str(local_path).endswith((".jsonl", "vsptrainagents"))

    def upload_text(self, content: str, remote_path: str, **kwargs) -> str:
        self.calls.append(f"secret:{remote_path}")
        self.files[remote_path] = content
        return remote_path

    def run(self, command: str, **kwargs):
        self.calls.append("run")
        return 0, ""

    def _log_lines(self) -> list[str]:
        if self.fail:
            return ["=== TRAIN_START: mock", "=== TRAIN_FAILED: mock forced failure"]
        lines = ["=== TRAIN_START: Qwen/Qwen2.5-0.5B-Instruct (mock)"]
        lines += [f"=== TRAIN_EPOCH: {i + 1}.00/{self.epochs} loss={1.0 - i * 0.2:.4f}"
                  for i in range(self.epochs)]
        lines.append("=== EVAL_GATE: baseline_eval_loss=0.5000 tuned_eval_loss=0.4000 "
                     "improvement=+0.1000 (passed)")
        lines.append("=== TRAIN_SUCCESS: merged=output/merged gguf=output/model.gguf (mock)")
        return lines

    def spawn(self, command: str, *, log_path: str, workdir: str, **kwargs):
        self.calls.append(f"spawn:{workdir}")
        self.files[log_path] = "\n".join(self._log_lines())
        self.files[log_path.replace("train.log", "train.exit")] = "1" if self.fail else "0"
        return 0, ""

    def tail(self, remote_path: str, lines: int = 200, **kwargs) -> str:
        return "\n".join(self.files.get(remote_path, "").splitlines()[-lines:])

    def exists(self, remote_path: str, **kwargs) -> bool:
        return remote_path in self.files

    def read_text(self, remote_path: str, **kwargs) -> str:
        return self.files.get(remote_path, "0")

    def remove(self, remote_path: str, **kwargs) -> None:
        self.calls.append(f"remove:{remote_path}")
        self.files.pop(remote_path, None)

    def pause(self, machine_id=None) -> bool:
        self.paused = True
        self.calls.append("pause")
        return True

    def download(self, remote_path: str, local_path: str) -> bool:
        out = Path(local_path)
        (out / "merged").mkdir(parents=True, exist_ok=True)
        (out / "merged" / "config.json").write_text('{"mock": true}\n')
        (out / "merged" / "model.safetensors").write_bytes(b"mock-weights")
        (out / "model.gguf").write_bytes(b"mock-gguf-q4_k_m")
        metrics = {"baseline_eval_loss": 0.5, "tuned_eval_loss": 0.4,
                   "eval_loss_improvement": 0.1, "eval_samples": 4, "mock": True}
        (out / "metrics.json").write_text(json.dumps(metrics, indent=2))
        return True


def run_training_job(cfg: Config, *, spec_kwargs: dict[str, Any], hf_token: str,
                     artifact_dir: Path, mock_fail: bool = False) -> dict[str, Any]:
    """Run one job through RemoteTrainingJob (mock or real transport)."""
    if not ensure_engine(cfg):
        raise RuntimeError(f"vsptrainagents engine not found at {cfg.engine_path}")
    from vsptrainagents.jobs import JobLayout, RemoteTrainingJob
    from vsptrainagents.trainers.planner import TrainingSpec

    spec = TrainingSpec(**spec_kwargs)
    if cfg.runner_mode == "mock":
        transport: Any = FakeTransport(cfg, fail=mock_fail, epochs=spec.epochs)
        interval = 1
    else:
        from vsptrainagents.transport import JarvisTransport

        transport = JarvisTransport()
        _refuse_adopted_instance(transport)
        interval = 20

    job = RemoteTrainingJob(
        transport, spec,
        job=JobLayout(job_id=f"hosted-{spec_kwargs['name']}-{int(time.time())}"),
        hf_token=hf_token or None,
        timeout=cfg.job_timeout_sec, interval=interval,
    )
    started = time.time()
    try:
        result = job.run()
    finally:
        finished = time.time()
    if result.get("status") == "succeeded":
        job.download(artifact_dir)
    elapsed_min = (finished - started) / 60.0
    billed_minutes = max(elapsed_min, cfg.mock_gpu_minutes) if cfg.runner_mode == "mock" else elapsed_min
    return {
        **result,
        "started_at": started,
        "finished_at": finished,
        "gpu_minutes": round(billed_minutes, 3),
        "log_tail": (result.get("log_tail") or "")[-8000:],
    }


def _refuse_adopted_instance(transport: Any) -> None:
    """Pooled-account isolation: never train a user's job on an adopted instance.

    A running instance from someone else stops the run; a paused instance named
    like an engine job (train-*) is a leftover from a prior hosted job and is
    destroyed so RemoteTrainingJob provisions a fresh, per-job instance.
    """
    from vsptrainagents.transport import TransportError

    active = transport.active_instance()
    if not active:
        return
    status = str(active.get("status", "")).lower()
    name = str(active.get("name", ""))
    if status == "running":
        raise TransportError(
            "pooled worker refuses to adopt a running instance for another user's job "
            f"(instance {active.get('machine_id')}); serialized worker + per-job-create only"
        )
    if name.startswith("train-"):
        try:
            transport.destroy(str(active.get("machine_id")))
        except Exception:  # noqa: BLE001,S110 - let RemoteTrainingJob surface a clear error
            pass
