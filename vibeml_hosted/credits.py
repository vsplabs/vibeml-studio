"""Credit metering: $5 starter pool, GPU minutes + LLM tokens.

1 credit-cent = $0.01 USD. GPU price comes from the engine planner
(GPU_PRICES_INR_PER_HOUR), converted INR->USD and marked up by CREDIT_MARKUP.
LLM tokens are priced per 1k tokens. Every movement is a ledger row and the
user balance is updated in the same transaction.
"""

from __future__ import annotations

import math
import sqlite3
import time
from dataclasses import dataclass

from vibeml_hosted.config import Config

_FALLBACK_GPU_INR_PER_HOUR = {"A30": 38.88, "L4": 41.31, "A100": 84.24, "H100": 194.40}


@dataclass(frozen=True)
class Tier:
    name: str
    grant_cents: int
    max_upload_mb: int
    max_gpu_minutes: float
    max_concurrent_jobs: int
    max_epochs: int
    max_samples: int


TIERS: dict[str, Tier] = {
    "starter": Tier("starter", 500, 50, 120.0, 1, 10, 20_000),
}


def tier_for(cfg: Config, name: str = "starter") -> Tier:
    base = TIERS.get(name, TIERS["starter"])
    return Tier(
        base.name,
        cfg.starter_grant_cents,
        min(base.max_upload_mb, cfg.max_upload_mb),
        base.max_gpu_minutes,
        base.max_concurrent_jobs,
        base.max_epochs,
        base.max_samples,
    )


def gpu_inr_per_hour(gpu: str) -> float:
    try:
        from vsptrainagents.trainers.planner import GPU_PRICES_INR_PER_HOUR

        return float(GPU_PRICES_INR_PER_HOUR.get(gpu, _FALLBACK_GPU_INR_PER_HOUR.get(gpu, 84.24)))
    except Exception:  # noqa: BLE001
        return float(_FALLBACK_GPU_INR_PER_HOUR.get(gpu, 84.24))


def gpu_cost_cents(minutes: float, gpu: str, cfg: Config) -> int:
    if minutes <= 0:
        return 0
    usd = (minutes / 60.0) * gpu_inr_per_hour(gpu) / cfg.inr_per_usd * cfg.credit_markup
    return max(1, math.ceil(usd * 100))


def llm_cost_cents(tokens: int, cfg: Config) -> int:
    if tokens <= 0:
        return 0
    usd = (tokens / 1000.0) * cfg.llm_usd_per_1k_tokens
    return max(1, math.ceil(usd * 100))


def _ledger(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    kind: str,
    amount_cents: int,
    job_id: str | None = None,
    dataset_id: str | None = None,
    gpu_minutes: float | None = None,
    llm_tokens: int | None = None,
    cost_usd: float | None = None,
    note: str = "",
) -> None:
    conn.execute(
        "UPDATE users SET balance_cents = balance_cents + ? WHERE id = ?", (amount_cents, user_id)
    )
    conn.execute(
        "INSERT INTO credit_ledger (user_id, job_id, dataset_id, kind, amount_cents,"
        " gpu_minutes, llm_tokens, cost_usd, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (user_id, job_id, dataset_id, kind, amount_cents, gpu_minutes, llm_tokens, cost_usd, note, time.time()),
    )


def grant_starter(conn: sqlite3.Connection, user_id: int, cfg: Config) -> None:
    with conn:
        _ledger(conn, user_id, kind="grant", amount_cents=cfg.starter_grant_cents,
                cost_usd=cfg.starter_grant_cents / 100.0, note="$5 starter credit pool")


def charge_llm(
    conn: sqlite3.Connection, user_id: int, dataset_id: str, tokens: int, cfg: Config
) -> int:
    cents = llm_cost_cents(tokens, cfg)
    if cents:
        with conn:
            _ledger(conn, user_id, kind="llm_charge", amount_cents=-cents, dataset_id=dataset_id,
                    llm_tokens=tokens, cost_usd=cents / 100.0, note=f"{tokens} LLM tokens (agent guidance)")
    return cents


def place_hold(
    conn: sqlite3.Connection, user_id: int, job_id: str, estimate_cents: int, minutes: float, gpu: str
) -> None:
    with conn:
        _ledger(conn, user_id, kind="hold", amount_cents=-estimate_cents, job_id=job_id,
                gpu_minutes=minutes, cost_usd=estimate_cents / 100.0,
                note=f"pre-job hold: {gpu} ~{minutes:.1f} min estimate")


def settle_job(
    conn: sqlite3.Connection, user_id: int, job_id: str, *, estimate_cents: int,
    actual_gpu_cents: int, gpu_minutes: float,
) -> int:
    """Refund/charge the difference between hold and actual GPU cost. Returns total GPU cents."""
    diff = estimate_cents - actual_gpu_cents
    with conn:
        _ledger(conn, user_id, kind="gpu_settlement", amount_cents=diff, job_id=job_id,
                gpu_minutes=gpu_minutes, cost_usd=actual_gpu_cents / 100.0,
                note=f"GPU settlement actual={actual_gpu_cents}c estimate={estimate_cents}c "
                     f"minutes={gpu_minutes:.2f} (refund={max(diff,0)}c)")
    return actual_gpu_cents
