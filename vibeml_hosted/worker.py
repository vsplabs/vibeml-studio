"""Serialized job worker: queued -> running -> succeeded/failed, then settle.

One worker thread = one GPU job at a time globally (starter fair-use). Each
job gets its own remote dir (JobLayout hosted-<name>-<ts>) and its own
JarvisLabs instance in real mode; RemoteTrainingJob auto-pauses only
instances that job created.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from vibeml_hosted import credits
from vibeml_hosted.config import Config
from vibeml_hosted.crypto import decrypt_text, redact
from vibeml_hosted.db import Database
from vibeml_hosted.engine import org_repo, parse_markers, run_training_job


class JobWorker:
    def __init__(self, cfg: Config, db: Database) -> None:
        self.cfg, self.db = cfg, db
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- queue plumbing -----------------------------------------------------
    def start(self) -> None:
        if not self.cfg.autostart_worker or self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name="vibeml-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            row = self.db.conn.execute(
                "SELECT id FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1"
            ).fetchone()
            if row is None:
                self._stop.wait(1.0)
                continue
            self.process(row["id"])

    def run_once(self, job_id: str) -> dict[str, Any]:
        """Synchronous processing (tests / scripts)."""
        return self.process(job_id)

    # -- one job ------------------------------------------------------------
    def process(self, job_id: str) -> dict[str, Any]:
        conn = self.db.conn
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job is None or job["status"] != "queued":
            return {"job_id": job_id, "status": job["status"] if job else "missing"}
        dataset = conn.execute("SELECT * FROM datasets WHERE id=?", (job["dataset_id"],)).fetchone()
        user = conn.execute("SELECT * FROM users WHERE id=?", (job["user_id"],)).fetchone()
        with conn:
            conn.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?",
                         (time.time(), job_id))

        artifact_dir = Path(job["artifact_dir"] or (self.cfg.data_dir / "artifacts" / job_id))
        artifact_dir.mkdir(parents=True, exist_ok=True)
        hf_token, hf_repo = self._resolve_hf(job)
        spec_kwargs = {
            "name": job["model_name"],
            "dataset": dataset["train_path"],
            "eval_dataset": dataset["eval_path"],
            "dataset_samples": dataset["sample_count"],
            "base_model": job["base_model"],
            "epochs": job["epochs"],
            "learning_rate": job["lr"],
            "gpu": job["gpu"],
            "quantize": job["quantize"],
            "backend": "jarvis",
            "auto_pause": True,
            "push_to_hf": hf_repo,
            "private": True,
        }
        started = time.time()
        result: dict[str, Any] = {}
        error = ""
        try:
            result = run_training_job(
                self.cfg, spec_kwargs=spec_kwargs, hf_token=hf_token,
                artifact_dir=artifact_dir, mock_fail=job_id.startswith("mockfail"),
            )
        except Exception as exc:  # noqa: BLE001 - any engine/transport error fails the job, not the server
            error = redact(str(exc))
            result = {"status": "failed", "log_tail": error, "started_at": started,
                      "finished_at": time.time(), "instance_id": None,
                      "gpu_minutes": max((time.time() - started) / 60.0,
                                         self.cfg.mock_gpu_minutes if self.cfg.runner_mode == "mock" else 0)}
        finally:
            if hf_repo and job["hf_mode"] == "user_token":
                with conn:
                    conn.execute("DELETE FROM hf_tokens WHERE user_id=?", (job["user_id"],))

        status = "succeeded" if result.get("status") == "succeeded" and not error else "failed"
        gpu_minutes = float(result.get("gpu_minutes") or 0.0)
        actual_cents = credits.gpu_cost_cents(gpu_minutes, job["gpu"], self.cfg)
        credits.settle_job(conn, job["user_id"], job_id, estimate_cents=job["estimated_cost_cents"],
                           actual_gpu_cents=actual_cents, gpu_minutes=gpu_minutes)
        total_cents = actual_cents + credits.llm_cost_cents(int(job["llm_tokens"] or 0), self.cfg)
        metrics_path = artifact_dir / "metrics.json"
        metrics = metrics_path.read_text() if metrics_path.is_file() else None
        log_tail = redact(str(result.get("log_tail") or error or ""))
        with conn:
            conn.execute(
                "UPDATE jobs SET status=?, actual_gpu_minutes=?, total_cost_cents=?, log_tail=?,"
                " metrics_json=?, error=?, instance_id=?, finished_at=? WHERE id=?",
                (status, gpu_minutes, total_cents, log_tail, metrics, error or None,
                 str(result.get("instance_id") or "") or None, time.time(), job_id),
            )
        self._apply_retention(user, dataset)
        return {"job_id": job_id, "status": status, "gpu_minutes": gpu_minutes,
                "total_cost_cents": total_cents, "markers": parse_markers(log_tail)}

    def _resolve_hf(self, job: Any) -> tuple[str, str | None]:
        token, repo = "", None
        if job["hf_mode"] == "user_token":
            row = self.db.conn.execute(
                "SELECT encrypted_token FROM hf_tokens WHERE user_id=?", (job["user_id"],)
            ).fetchone()
            if row:
                token = decrypt_text(row["encrypted_token"], self.cfg.secret_key)
                repo = job["hf_repo"] or org_repo(self.cfg, job["model_name"])
        elif job["hf_mode"] == "org" and self.cfg.hf_org_token:
            token, repo = self.cfg.hf_org_token, job["hf_repo"] or org_repo(self.cfg, job["model_name"])
        return token, repo

    def _apply_retention(self, user: Any, dataset: Any) -> None:
        if not user or not user["delete_dataset_after_job"] or not dataset:
            return
        for key in ("train_path", "eval_path", "original_path"):
            path = dataset[key]
            if path and Path(path).is_file():
                Path(path).unlink(missing_ok=True)
        with self.db.conn:
            self.db.conn.execute(
                "UPDATE datasets SET status='deleted', train_path=NULL, eval_path=NULL,"
                " original_path=NULL WHERE id=?", (dataset["id"],),
            )
