"""Server-side configuration. Secrets live only here (env / .env), never to the browser."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _db_path_from_url(url: str) -> Path:
    if url.startswith("sqlite:///"):
        raw = url[len("sqlite:///") :]
        return Path(raw) if Path(raw).is_absolute() else ROOT / raw
    if url.startswith("sqlite://"):
        return ROOT / url[len("sqlite://") :]
    raise ValueError(
        f"unsupported DATABASE_URL {url!r}: the MVP uses SQLite; "
        "set DATABASE_URL=sqlite:///./vibeml_hosted.db (Postgres is a documented prod swap)"
    )


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8000
    db_path: Path = field(default_factory=lambda: ROOT / "vibeml_hosted.db")
    data_dir: Path = field(default_factory=lambda: ROOT / "data")
    engine_path: Path = field(default_factory=lambda: ROOT.parent / "model-train-agent")
    secret_key: str = "dev-insecure-change-me"
    # Pooled provider keys — server env only, never serialized to clients.
    jarvislabs_api_token: str = ""
    hf_org_token: str = ""
    hf_org_namespace: str = "vibeml-users"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_provider: str = "auto"  # auto | mock | openai
    runner_mode: str = "mock"  # mock | real
    autostart_worker: bool = True
    # Google sign-in (OAuth2). Secret is server-env only. Empty redirect_uri
    # means "derive from the request Host" (correct for any local port).
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    google_provider: str = "auto"  # auto | mock | google
    # Cloudflare intake (R2 bucket + Worker deploy; server env only, never
    # serialized to clients). May live in the engine checkout's .env.
    cloudflare_api_token: str = ""
    cloudflare_account_id: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Metering
    inr_per_usd: float = 83.5
    credit_markup: float = 1.4
    llm_usd_per_1k_tokens: float = 0.002
    starter_grant_cents: int = 500  # $5.00 starter tier
    max_upload_mb: int = 50
    job_timeout_sec: int = 6 * 3600
    mock_gpu_minutes: float = 30.0

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Config:
        _load_dotenv(env_file or ROOT / ".env")
        env = os.environ
        cfg = cls()
        cfg.host = env.get("VIBEML_HOST", cfg.host)
        cfg.port = int(env.get("VIBEML_PORT", cfg.port))
        if env.get("DATABASE_URL"):
            cfg.db_path = _db_path_from_url(env["DATABASE_URL"])
        if env.get("VIBEML_DATA_DIR"):
            cfg.data_dir = Path(env["VIBEML_DATA_DIR"]).expanduser()
        if env.get("VSP_ENGINE_PATH"):
            cfg.engine_path = Path(env["VSP_ENGINE_PATH"]).expanduser()
        # Fallback secrets source: the engine checkout's .env (setdefault
        # semantics in _load_dotenv mean this repo's .env still wins).
        _load_dotenv(Path(cfg.engine_path) / ".env")
        cfg.secret_key = env.get("VIBEML_SECRET_KEY", cfg.secret_key)
        cfg.jarvislabs_api_token = env.get("JARVIS_LABS_API_TOKEN", "")
        cfg.hf_org_token = env.get("HF_TOKEN", "")
        cfg.hf_org_namespace = env.get("HF_ORG_NAMESPACE", cfg.hf_org_namespace)
        cfg.llm_base_url = env.get("LLM_BASE_URL", cfg.llm_base_url).rstrip("/")
        cfg.llm_api_key = env.get("LLM_API_KEY", "")
        cfg.llm_model = env.get("LLM_MODEL", cfg.llm_model)
        cfg.llm_provider = env.get("LLM_PROVIDER", cfg.llm_provider).lower()
        cfg.runner_mode = env.get("VIBEML_RUNNER", cfg.runner_mode).lower()
        cfg.google_client_id = env.get("GOOGLE_CLIENT_ID", "")
        cfg.google_client_secret = env.get("GOOGLE_CLIENT_SECRET", "")
        cfg.google_redirect_uri = env.get("GOOGLE_REDIRECT_URI", "")
        cfg.google_provider = env.get("GOOGLE_PROVIDER", cfg.google_provider).lower()
        cfg.cloudflare_api_token = env.get("CLOUDFLARE_API_TOKEN", "")
        cfg.cloudflare_account_id = env.get("CLOUDFLARE_ACCOUNT_ID", "")
        cfg.telegram_bot_token = env.get("TELEGRAM_BOT_TOKEN", "")
        cfg.telegram_chat_id = env.get("TELEGRAM_CHAT_ID", "")
        if env.get("VIBEML_AUTOSTART_WORKER", "").lower() in {"0", "false", "no"}:
            cfg.autostart_worker = False
        cfg.inr_per_usd = float(env.get("INR_PER_USD", cfg.inr_per_usd))
        cfg.credit_markup = float(env.get("CREDIT_MARKUP", cfg.credit_markup))
        cfg.llm_usd_per_1k_tokens = float(env.get("LLM_USD_PER_1K_TOKENS", cfg.llm_usd_per_1k_tokens))
        cfg.starter_grant_cents = int(env.get("STARTER_GRANT_CENTS", cfg.starter_grant_cents))
        cfg.max_upload_mb = int(env.get("MAX_UPLOAD_MB", cfg.max_upload_mb))
        cfg.job_timeout_sec = int(env.get("JOB_TIMEOUT_SEC", cfg.job_timeout_sec))
        cfg.mock_gpu_minutes = float(env.get("MOCK_GPU_MINUTES", cfg.mock_gpu_minutes))
        if cfg.runner_mode == "real" and not cfg.jarvislabs_api_token:
            raise ValueError(
                "VIBEML_RUNNER=real requires JARVIS_LABS_API_TOKEN (pooled key, server env only)"
            )
        return cfg

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
