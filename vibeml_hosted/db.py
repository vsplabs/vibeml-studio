"""SQLite storage: users, sessions, credit ledger, datasets, jobs, HF tokens."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'starter',
    balance_cents INTEGER NOT NULL DEFAULT 0,
    delete_dataset_after_job INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS credit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    job_id TEXT,
    dataset_id TEXT,
    kind TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    gpu_minutes REAL,
    llm_tokens INTEGER,
    cost_usd REAL,
    note TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS datasets (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'audited',
    size_bytes INTEGER NOT NULL,
    sample_count INTEGER NOT NULL,
    goal_text TEXT,
    llm_suggestion TEXT,
    llm_tokens INTEGER NOT NULL DEFAULT 0,
    audit_json TEXT NOT NULL,
    split_json TEXT NOT NULL,
    train_path TEXT,
    eval_path TEXT,
    report_path TEXT,
    original_path TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    dataset_id TEXT NOT NULL REFERENCES datasets(id),
    model_name TEXT NOT NULL,
    base_model TEXT NOT NULL,
    gpu TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    epochs INTEGER NOT NULL DEFAULT 3,
    lr REAL NOT NULL DEFAULT 0.0002,
    quantize TEXT NOT NULL DEFAULT 'q4_k_m',
    estimated_minutes REAL NOT NULL,
    estimated_cost_cents INTEGER NOT NULL,
    actual_gpu_minutes REAL,
    llm_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_cents INTEGER,
    hf_mode TEXT NOT NULL DEFAULT 'none',
    hf_repo TEXT,
    instance_id TEXT,
    artifact_dir TEXT,
    log_tail TEXT NOT NULL DEFAULT '',
    metrics_json TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS hf_tokens (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    encrypted_token TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class Database:
    """Thread-local connections so HTTP threads and the worker never share one."""

    def __init__(self, db_path: Path) -> None:
        self.path = Path(db_path)
        self._local = threading.local()
        conn = connect(self.path)
        conn.executescript(SCHEMA)
        # Additive migrations for pre-Google databases (running server DBs).
        cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        if "auth_provider" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN auth_provider TEXT NOT NULL DEFAULT 'password'")
        if "google_sub" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
        job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "lr" not in job_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN lr REAL NOT NULL DEFAULT 0.0002")
        conn.commit()
        conn.close()

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self.path)
            self._local.conn = conn
        return conn

    def now(self) -> float:
        return time.time()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
