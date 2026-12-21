"""VibeML Studio HTTP API + static frontend (stdlib only, no server deps)."""

from __future__ import annotations

import base64
import json
import re
import time
import uuid
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from vibeml_hosted import credits
from vibeml_hosted.config import Config
from vibeml_hosted.crypto import (
    encrypt_text,
    hash_password,
    hash_token,
    looks_like_hf_token,
    new_session_token,
    redact,
    verify_password,
)
from vibeml_hosted.db import Database
from vibeml_hosted.engine import (
    clean_audit_split,
    engine_available,
    org_repo,
    parse_markers,
    plan_run,
)
from vibeml_hosted.google_auth import build_authorize_url, get_google_provider
from vibeml_hosted.llm import get_provider
from vibeml_hosted.worker import JobWorker

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "vibeml_session"
GOOGLE_STATE_COOKIE = "vibeml_oauth_state"
SESSION_TTL_SEC = 7 * 24 * 3600
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


def _user_dict(row: Any) -> dict[str, Any]:
    try:
        provider = row["auth_provider"]
    except (IndexError, KeyError, TypeError):
        provider = "password"
    return {"id": row["id"], "email": row["email"], "tier": row["tier"],
            "balance_cents": row["balance_cents"], "auth_provider": provider,
            "delete_dataset_after_job": bool(row["delete_dataset_after_job"])}


class HostedServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cfg: Config, db: Database, worker: JobWorker) -> None:
        self.cfg, self.db, self.worker = cfg, db, worker
        super().__init__((cfg.host, cfg.port), Handler)


def make_server(cfg: Config | None = None) -> HostedServer:
    cfg = cfg or Config.from_env()
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    worker = JobWorker(cfg, db)
    server = HostedServer(cfg, db, worker)
    if cfg.autostart_worker:
        worker.start()
    return server


class Handler(BaseHTTPRequestHandler):
    server: HostedServer

    # -- plumbing -----------------------------------------------------------
    def log_message(self, format: str, *args: Any) -> None:
        pass  # keep test output clean; job logs are the audit trail

    def _send_json(self, status: int, payload: Any, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        for name, value in extra_headers or []:
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, body: bytes, content_type: str,
                    extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        for name, value in extra_headers or []:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_redirect(self, location: str, extra_headers: list[tuple[str, str]] | None = None) -> None:
        self._send_bytes(302, b"", "text/plain", [("Location", location), *(extra_headers or [])])

    def _body_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > 200 * 1024 * 1024:
            raise ApiError(413, "request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "invalid JSON body") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "JSON body must be an object")
        return payload

    def _session_token(self) -> str:
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else ""

    def _require_user(self) -> Any:
        token = self._session_token()
        if not token:
            raise ApiError(401, "login required")
        row = self.server.db.conn.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id"
            " WHERE s.token_hash=? AND s.expires_at>?",
            (hash_token(token), time.time()),
        ).fetchone()
        if row is None:
            raise ApiError(401, "invalid or expired session")
        return row

    def _start_session(self, user_id: int) -> str:
        token = new_session_token()
        now = time.time()
        with self.server.db.conn:
            self.server.db.conn.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                (hash_token(token), user_id, now, now + SESSION_TTL_SEC),
            )
        return token

    def _cookie_header(self, token: str) -> list[tuple[str, str]]:
        value = f"{SESSION_COOKIE}={token}; HttpOnly; Path=/; SameSite=Lax; Max-Age={SESSION_TTL_SEC}"
        return [("Set-Cookie", value)]

    # -- routing ------------------------------------------------------------
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            path = unquote(urlparse(self.path).path)
            if method == "GET" and path in {"/", "/index.html"}:
                return self._serve_static("index.html")
            if method == "GET" and path.startswith("/static/"):
                return self._serve_static(path[len("/static/"):])
            routes = [
                ("GET", r"^/api/health$", self._health),
                ("POST", r"^/api/auth/signup$", self._signup),
                ("POST", r"^/api/auth/login$", self._login),
                ("POST", r"^/api/auth/logout$", self._logout),
                ("POST", r"^/api/auth/guest$", self._guest),
                ("GET", r"^/api/auth/google$", self._google_start),
                ("GET", r"^/api/auth/google/callback$", self._google_callback),
                ("GET", r"^/api/auth/google/mock$", self._google_mock_submit),
                ("GET", r"^/api/me$", self._me),
                ("GET", r"^/api/credits$", self._credits_view),
                ("POST", r"^/api/datasets$", self._create_dataset),
                ("GET", r"^/api/datasets$", self._list_datasets),
                ("GET", r"^/api/datasets/([^/]+)$", self._get_dataset),
                ("POST", r"^/api/datasets/([^/]+)/plan$", self._plan_dataset),
                ("POST", r"^/api/jobs$", self._create_job),
                ("GET", r"^/api/jobs$", self._list_jobs),
                ("GET", r"^/api/jobs/([^/]+)$", self._get_job),
                ("GET", r"^/api/jobs/([^/]+)/artifacts$", self._job_artifacts),
                ("GET", r"^/api/jobs/([^/]+)/download/(.+)$", self._job_download),
                ("POST", r"^/api/hf-token$", self._store_hf_token),
                ("DELETE", r"^/api/hf-token$", self._delete_hf_token),
            ]
            for want_method, pattern, fn in routes:
                if method != want_method:
                    continue
                match = re.match(pattern, path)
                if match:
                    return fn(*match.groups())
            raise ApiError(404, "not found")
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": redact(str(exc))})

    def _serve_static(self, name: str) -> None:
        target = (STATIC_DIR / name).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            raise ApiError(404, "not found")
        if not target.is_file():
            raise ApiError(404, "not found")
        kind = "text/html; charset=utf-8" if target.suffix == ".html" else (
            "text/javascript" if target.suffix == ".js" else "text/css")
        self._send_bytes(200, target.read_bytes(), kind)

    # -- auth ---------------------------------------------------------------
    def _health(self) -> None:
        try:
            google_mode = get_google_provider(self.server.cfg).name
        except Exception:  # noqa: BLE001 - misconfigured Google must not break health
            google_mode = "misconfigured"
        self._send_json(200, {"ok": True, "runner": self.server.cfg.runner_mode,
                              "google_mode": google_mode,
                              "engine_available": engine_available(self.server.cfg)})

    def _signup(self) -> None:
        payload = self._body_json()
        email = str(payload.get("email", "")).strip().lower()
        password = str(payload.get("password", ""))
        if not EMAIL_RE.match(email):
            raise ApiError(400, "a valid email is required")
        if len(password) < 8:
            raise ApiError(400, "password must be at least 8 characters")
        conn = self.server.db.conn
        if conn.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise ApiError(409, "an account with this email already exists")
        pw_hash, salt = hash_password(password)
        with conn:
            cur = conn.execute(
                "INSERT INTO users (email, password_hash, password_salt, created_at) VALUES (?,?,?,?)",
                (email, pw_hash, salt, time.time()),
            )
            user_id = int(cur.lastrowid)
        credits.grant_starter(conn, user_id, self.server.cfg)
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        token = self._start_session(user_id)
        self._send_json(201, {"token": token, "user": _user_dict(user)}, self._cookie_header(token))

    def _login(self) -> None:
        payload = self._body_json()
        email = str(payload.get("email", "")).strip().lower()
        password = str(payload.get("password", ""))
        row = self.server.db.conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if row is None or not verify_password(password, row["password_hash"], row["password_salt"]):
            raise ApiError(401, "invalid email or password")
        token = self._start_session(row["id"])
        self._send_json(200, {"token": token, "user": _user_dict(row)}, self._cookie_header(token))

    def _guest(self) -> None:
        """Beta access: silent free guest account per browser — no login asked.

        The frontend calls this once when there is no session. The guest gets
        the same free $5 starter pool as a signup; set a password/Google later
        when accounts become mandatory. Data stays isolated per guest cookie.
        """
        conn = self.server.db.conn
        email = f"guest-{new_session_token()[:12].lower()}@beta.local"
        pw_hash, salt = hash_password(new_session_token())
        with conn:
            cur = conn.execute(
                "INSERT INTO users (email, password_hash, password_salt, auth_provider, created_at)"
                " VALUES (?,?,?,'guest',?)",
                (email, pw_hash, salt, time.time()),
            )
            user_id = int(cur.lastrowid)
        credits.grant_starter(conn, user_id, self.server.cfg)
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        token = self._start_session(user_id)
        self._send_json(201, {"token": token, "user": _user_dict(user)}, self._cookie_header(token))

    def _logout(self) -> None:
        token = self._session_token()
        if token:
            with self.server.db.conn:
                self.server.db.conn.execute("DELETE FROM sessions WHERE token_hash=?", (hash_token(token),))
        self._send_json(200, {"ok": True})

    # -- Google sign-in -----------------------------------------------------
    def _google_redirect_uri(self) -> str:
        cfg = self.server.cfg
        if cfg.google_redirect_uri:
            return cfg.google_redirect_uri
        host = self.headers.get("Host") or f"{cfg.host}:{cfg.port}"
        scheme = "https" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else "http"
        return f"{scheme}://{host}/api/auth/google/callback"

    def _auth_error_redirect(self, key: str) -> None:
        self._send_redirect(f"/#auth_error={key}")

    def _state_valid(self, state: str, *, consume: bool) -> bool:
        conn = self.server.db.conn
        jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        morsel = jar.get(GOOGLE_STATE_COOKIE)
        cookie_state = morsel.value if morsel else ""
        if not state or state != cookie_state:
            return False
        row = conn.execute(
            "SELECT expires_at FROM oauth_states WHERE state_hash=?", (hash_token(state),)
        ).fetchone()
        if row is None or row["expires_at"] < time.time():
            return False
        if consume:
            with conn:
                conn.execute("DELETE FROM oauth_states WHERE state_hash=?", (hash_token(state),))
        return True

    def _google_start(self) -> None:
        cfg = self.server.cfg
        try:
            provider = get_google_provider(cfg)
        except Exception:  # noqa: BLE001
            return self._auth_error_redirect("google_not_configured")
        state = new_session_token()
        with self.server.db.conn:
            self.server.db.conn.execute(
                "INSERT INTO oauth_states (state_hash, expires_at) VALUES (?,?)",
                (hash_token(state), time.time() + 600),
            )
        cookie = (f"{GOOGLE_STATE_COOKIE}={state}; HttpOnly; Path=/api/auth/google; "
                  "SameSite=Lax; Max-Age=600")
        if provider.name == "mock":
            # Local demo only: never redirect to real Google with a placeholder
            # client_id (that is Google's 401 invalid_client). Show a local
            # account chooser that feeds the same callback as mock:<email>.
            page = (
                "<!doctype html><title>VibeML Google sign-in (mock)</title>"
                "<body style='font-family:system-ui;background:#0b0e14;color:#e6edf3;padding:32px'>"
                "<h2>Sign in with Google <small>(local mock)</small></h2>"
                "<p>No real Google account is contacted. Enter any email to sign in locally; "
                "set GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET for real Google sign-in.</p>"
                "<form method='get' action='/api/auth/google/mock'>"
                "<input type='hidden' name='state' value='" + state + "'>"
                "<label>Email <input name='email' type='email' required placeholder='you@example.com'></label> "
                "<button type='submit'>Continue</button></form></body>"
            )
            return self._send_bytes(200, page.encode(), "text/html; charset=utf-8",
                                    [("Set-Cookie", cookie)])
        self._send_redirect(
            build_authorize_url(cfg, self._google_redirect_uri(), state),
            [("Set-Cookie", cookie)],
        )

    def _google_mock_submit(self) -> None:
        if get_google_provider(self.server.cfg).name != "mock":
            return self._auth_error_redirect("google_failed")
        query = parse_qs(urlparse(self.path).query)
        email = (query.get("email") or [""])[0].strip().lower()
        state = (query.get("state") or [""])[0]
        if not self._state_valid(state, consume=False):
            return self._auth_error_redirect("invalid_state")
        if not EMAIL_RE.match(email):
            return self._auth_error_redirect("google_failed")
        qs = urlencode({"code": f"mock:{email}", "state": state})
        self._send_redirect(f"/api/auth/google/callback?{qs}")

    def _google_callback(self) -> None:
        cfg = self.server.cfg
        query = parse_qs(urlparse(self.path).query)
        code = (query.get("code") or [""])[0]
        state = (query.get("state") or [""])[0]
        if not self._state_valid(state, consume=True):
            return self._auth_error_redirect("invalid_state")
        try:
            info = get_google_provider(cfg).userinfo(code, self._google_redirect_uri())
        except Exception:  # noqa: BLE001 - never leak provider errors to the browser
            return self._auth_error_redirect("google_failed")
        email = str(info.get("email") or "").strip().lower()
        sub = str(info.get("sub") or "")
        if not EMAIL_RE.match(email) or not sub:
            return self._auth_error_redirect("google_failed")
        user_id = self._find_or_create_google_user(email, sub)
        token = self._start_session(user_id)
        clear = f"{GOOGLE_STATE_COOKIE}=; HttpOnly; Path=/api/auth/google; Max-Age=0"
        self._send_redirect("/", [*self._cookie_header(token), ("Set-Cookie", clear)])

    def _find_or_create_google_user(self, email: str, sub: str) -> int:
        conn, cfg = self.server.db.conn, self.server.cfg
        existing = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if existing is not None:
            if not existing["google_sub"]:
                with conn:
                    conn.execute("UPDATE users SET google_sub=? WHERE id=?", (sub, existing["id"]))
            return int(existing["id"])
        pw_hash, salt = hash_password(new_session_token())  # unusable password for Google-only users
        with conn:
            cur = conn.execute(
                "INSERT INTO users (email, password_hash, password_salt, auth_provider, google_sub, created_at)"
                " VALUES (?,?,?,'google',?,?)",
                (email, pw_hash, salt, sub, time.time()),
            )
            user_id = int(cur.lastrowid)
        credits.grant_starter(conn, user_id, cfg)
        return user_id

    def _me(self) -> None:
        self._send_json(200, {"user": _user_dict(self._require_user())})

    def _credits_view(self) -> None:
        user = self._require_user()
        rows = self.server.db.conn.execute(
            "SELECT * FROM credit_ledger WHERE user_id=? ORDER BY id DESC LIMIT 100", (user["id"],)
        ).fetchall()
        self._send_json(200, {"balance_cents": user["balance_cents"], "tier": user["tier"],
                              "ledger": [dict(r) for r in rows]})

    # -- datasets -----------------------------------------------------------
    def _create_dataset(self) -> None:
        user = self._require_user()
        cfg = self.server.cfg
        payload = self._body_json()
        filename = str(payload.get("filename") or "dataset.jsonl")
        suffix = Path(filename).suffix.lower()
        if suffix not in (".jsonl", ".ndjson", ".json", ".csv", ".tsv"):
            raise ApiError(400, "dataset must be .jsonl (ChatML), .json, .csv or .tsv")
        if payload.get("content_base64"):
            try:
                raw = base64.b64decode(str(payload["content_base64"]), validate=True)
            except ValueError:
                raise ApiError(400, "content_base64 is not valid base64") from None
        elif isinstance(payload.get("content_text"), str):
            raw = payload["content_text"].encode()
        else:
            raise ApiError(400, "provide content_base64 or content_text")
        tier = credits.tier_for(cfg, user["tier"])
        if len(raw) > tier.max_upload_mb * 1024 * 1024:
            raise ApiError(413, f"dataset exceeds the {tier.max_upload_mb} MB tier upload cap")
        if not raw.strip():
            raise ApiError(400, "dataset is empty")
        lines = [ln for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if suffix in (".jsonl", ".ndjson"):
            bad = 0
            for line in lines:
                try:
                    sample = json.loads(line)
                    if not isinstance(sample, dict) or not isinstance(sample.get("messages"), list) or not sample["messages"]:
                        bad += 1
                except ValueError:
                    bad += 1
            if bad:
                raise ApiError(400, f"{bad} line(s) are not ChatML JSON with a non-empty 'messages' list")
            sample_count = len(lines)
        elif suffix == ".json":
            try:
                parsed = json.loads(raw)
            except ValueError:
                raise ApiError(400, "dataset is not valid JSON") from None
            if isinstance(parsed, dict):
                records = next(
                    (parsed[k] for k in ("data", "rows", "examples") if isinstance(parsed.get(k), list)),
                    [parsed],
                )
            elif isinstance(parsed, list):
                records = parsed
            else:
                raise ApiError(400, "JSON dataset must be an array of records")
            sample_count = len(records)
        else:  # csv / tsv: first non-empty line is the header
            sample_count = max(0, len(lines) - 1)
        if sample_count > tier.max_samples:
            raise ApiError(413, f"dataset exceeds the {tier.max_samples} sample tier cap")

        conn = self.server.db.conn
        dataset_id = uuid.uuid4().hex[:16]
        work = cfg.data_dir / "users" / str(user["id"]) / "datasets" / dataset_id
        work.mkdir(parents=True, exist_ok=True)
        raw_path = work / f"raw{suffix}"
        raw_path.write_bytes(raw)
        try:
            result = clean_audit_split(
                cfg, raw_path, work,
                text_col=str(payload.get("text_col") or "") or None,
                label_col=str(payload.get("label_col") or "") or None,
                instruction_col=str(payload.get("instruction_col") or "") or None,
            )
        except ValueError as exc:
            raise ApiError(400, redact(str(exc))) from None
        suggestion, llm_tokens = None, 0
        goal = str(payload.get("goal") or "").strip()
        if goal and user["balance_cents"] > 0:
            try:
                suggestion, prompt_tokens, completion_tokens = get_provider(cfg).suggest(goal, result["audit"])
                llm_tokens = prompt_tokens + completion_tokens
                credits.charge_llm(conn, user["id"], dataset_id, llm_tokens, cfg)
            except Exception as exc:  # noqa: BLE001 - guidance is optional; never block upload
                suggestion = f"(guidance unavailable: {redact(str(exc))})"
        with conn:
            conn.execute(
                "INSERT INTO datasets (id,user_id,name,size_bytes,sample_count,goal_text,llm_suggestion,"
                "llm_tokens,audit_json,split_json,train_path,eval_path,report_path,original_path,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (dataset_id, user["id"], filename, len(raw), result["samples"], goal or None, suggestion,
                 llm_tokens, json.dumps(result["audit"]), json.dumps(result["split"]),
                 result["train_path"], result["eval_path"], str(work / "split_report.json"),
                 str(raw_path), time.time()),
            )
        plan = self._try_plan(payload, result, filename)
        self._send_json(201, {
            "dataset_id": dataset_id, "samples": result["samples"], "convert_report": result.get("convert"),
            "audit": result["audit"],
            "split": result["split"], "clean_report": result["clean_report"],
            "llm_suggestion": suggestion, "llm_tokens": llm_tokens, "plan": plan,
            "balance_cents": conn.execute("SELECT balance_cents FROM users WHERE id=?", (user["id"],)).fetchone()[0],
        })

    def _try_plan(self, payload: dict[str, Any], result: dict[str, Any], filename: str) -> dict[str, Any] | None:
        try:
            return plan_run(
                self.server.cfg, name=_safe_name(payload.get("model_name") or Path(filename).stem or "model"),
                train_path=result["train_path"], eval_path=result["eval_path"], samples=result["samples"],
                base_model=str(payload.get("base_model") or "Qwen/Qwen2.5-0.5B-Instruct"),
                epochs=int(payload.get("epochs") or 3), gpu=str(payload.get("gpu") or "auto"),
                quantize=str(payload.get("quantize") or "q4_k_m"),
            )
        except Exception:  # noqa: BLE001 - detailed plan endpoint reports the error
            return None

    def _own_dataset(self, user: Any, dataset_id: str) -> Any:
        row = self.server.db.conn.execute(
            "SELECT * FROM datasets WHERE id=? AND user_id=?", (dataset_id, user["id"])
        ).fetchone()
        if row is None:
            raise ApiError(404, "dataset not found")
        return row

    def _list_datasets(self) -> None:
        user = self._require_user()
        rows = self.server.db.conn.execute(
            "SELECT id,name,status,sample_count,size_bytes,created_at FROM datasets"
            " WHERE user_id=? ORDER BY created_at DESC", (user["id"],),
        ).fetchall()
        self._send_json(200, {"datasets": [dict(r) for r in rows]})

    def _get_dataset(self, dataset_id: str) -> None:
        user = self._require_user()
        row = self._own_dataset(user, dataset_id)
        data = dict(row)
        data["audit"] = json.loads(row["audit_json"])
        data["split"] = json.loads(row["split_json"])
        for key in ("audit_json", "split_json", "train_path", "eval_path", "original_path"):
            data.pop(key, None)
        self._send_json(200, {"dataset": data})

    def _plan_dataset(self, dataset_id: str) -> None:
        user = self._require_user()
        cfg = self.server.cfg
        payload = self._body_json()
        row = self._own_dataset(user, dataset_id)
        if not row["train_path"]:
            raise ApiError(400, "dataset files are no longer available (deleted after a job)")
        tier = credits.tier_for(cfg, user["tier"])
        epochs = int(payload.get("epochs") or 3)
        if not 1 <= epochs <= tier.max_epochs:
            raise ApiError(400, f"epochs must be 1..{tier.max_epochs} on the {tier.name} tier")
        try:
            plan = plan_run(
                cfg, name=_safe_name(payload.get("model_name") or "model"),
                train_path=row["train_path"], eval_path=row["eval_path"], samples=row["sample_count"],
                base_model=str(payload.get("base_model") or "Qwen/Qwen2.5-0.5B-Instruct"),
                epochs=epochs, lr=_lr_from(payload), gpu=str(payload.get("gpu") or "auto"),
                quantize=str(payload.get("quantize") or "q4_k_m"),
            )
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, redact(str(exc))) from None
        if plan["estimated_minutes"] > tier.max_gpu_minutes:
            raise ApiError(400, f"estimated {plan['estimated_minutes']:.0f} GPU minutes exceeds the "
                                f"{tier.max_gpu_minutes:.0f} min/job tier cap; reduce epochs/samples")
        plan["balance_cents"] = user["balance_cents"]
        plan["affordable"] = user["balance_cents"] >= plan["estimated_cost_cents"]
        self._send_json(200, {"plan": plan})

    # -- jobs ---------------------------------------------------------------
    def _create_job(self) -> None:
        user = self._require_user()
        cfg = self.server.cfg
        payload = self._body_json()
        conn = self.server.db.conn
        dataset = self._own_dataset(user, str(payload.get("dataset_id") or ""))
        if not dataset["train_path"]:
            raise ApiError(400, "dataset files are no longer available (deleted after a job)")
        model_name = _safe_name(payload.get("model_name") or "model")
        tier = credits.tier_for(cfg, user["tier"])
        epochs = int(payload.get("epochs") or 3)
        if not 1 <= epochs <= tier.max_epochs:
            raise ApiError(400, f"epochs must be 1..{tier.max_epochs} on the {tier.name} tier")
        running = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE user_id=? AND status IN ('queued','running')",
            (user["id"],),
        ).fetchone()["n"]
        if running >= tier.max_concurrent_jobs:
            raise ApiError(429, f"tier allows {tier.max_concurrent_jobs} concurrent job(s); wait for the current run")
        try:
            lr = _lr_from(payload)
            plan = plan_run(
                cfg, name=model_name, train_path=dataset["train_path"], eval_path=dataset["eval_path"],
                samples=dataset["sample_count"],
                base_model=str(payload.get("base_model") or "Qwen/Qwen2.5-0.5B-Instruct"),
                epochs=epochs, lr=lr, gpu=str(payload.get("gpu") or "auto"),
                quantize=str(payload.get("quantize") or "q4_k_m"),
            )
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, redact(str(exc))) from None
        if plan["estimated_minutes"] > tier.max_gpu_minutes:
            raise ApiError(400, f"estimated {plan['estimated_minutes']:.0f} GPU minutes exceeds the "
                                f"{tier.max_gpu_minutes:.0f} min/job tier cap")
        if user["balance_cents"] < plan["estimated_cost_cents"]:
            raise ApiError(402, f"insufficient credits: estimated {plan['estimated_cost_cents']}c, "
                                f"balance {user['balance_cents']}c")
        hf_mode, hf_repo = self._resolve_publish(payload, user, model_name)
        job_id = uuid.uuid4().hex[:20]
        artifact_dir = cfg.data_dir / "artifacts" / job_id
        with conn:
            conn.execute(
                "INSERT INTO jobs (id,user_id,dataset_id,model_name,base_model,gpu,status,epochs,lr,quantize,"
                "estimated_minutes,estimated_cost_cents,llm_tokens,hf_mode,hf_repo,artifact_dir,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, user["id"], dataset["id"], model_name,
                 str(payload.get("base_model") or "Qwen/Qwen2.5-0.5B-Instruct"), plan["gpu"],
                 "queued", epochs, lr, str(payload.get("quantize") or "q4_k_m"),
                 plan["estimated_minutes"], plan["estimated_cost_cents"], dataset["llm_tokens"],
                 hf_mode, hf_repo, str(artifact_dir), time.time()),
            )
        credits.place_hold(conn, user["id"], job_id, plan["estimated_cost_cents"],
                           plan["estimated_minutes"], plan["gpu"])
        self._send_json(201, {"job_id": job_id, "status": "queued", "plan": plan,
                              "hf_mode": hf_mode, "hf_repo": hf_repo})

    def _resolve_publish(self, payload: dict[str, Any], user: Any, model_name: str) -> tuple[str, str | None]:
        mode = str(payload.get("publish_hf") or "none").lower()
        if mode == "none":
            return "none", None
        if mode == "org":
            if not self.server.cfg.hf_org_token:
                raise ApiError(400, "org publishing is not configured (HF_TOKEN unset); choose download instead")
            repo = str(payload.get("hf_repo") or org_repo(self.server.cfg, model_name))
            if not REPO_RE.match(repo):
                raise ApiError(400, "hf_repo must look like 'org/name'")
            return "org", repo
        if mode == "user":
            token = str(payload.get("hf_token") or "").strip()
            if token:
                self._store_hf_token_value(user["id"], token)
            elif not self.server.db.conn.execute(
                "SELECT 1 FROM hf_tokens WHERE user_id=?", (user["id"],)
            ).fetchone():
                raise ApiError(400, "paste a fine-grained HF token at publish time (never at signup), "
                                    "or choose download/org")
            repo = str(payload.get("hf_repo") or "")
            if not REPO_RE.match(repo):
                raise ApiError(400, "hf_repo (e.g. yourname/your-model) is required for user-token publishing")
            return "user_token", repo
        raise ApiError(400, "publish_hf must be 'none', 'org' or 'user'")

    def _store_hf_token_value(self, user_id: int, token: str) -> None:
        if not looks_like_hf_token(token):
            raise ApiError(400, "token does not look like a Hugging Face token")
        with self.server.db.conn:
            self.server.db.conn.execute(
                "INSERT OR REPLACE INTO hf_tokens (user_id, encrypted_token, created_at) VALUES (?,?,?)",
                (user_id, encrypt_text(token.strip(), self.server.cfg.secret_key), time.time()),
            )

    def _store_hf_token(self) -> None:
        user = self._require_user()
        self._store_hf_token_value(user["id"], str(self._body_json().get("token") or ""))
        self._send_json(200, {"ok": True, "note": "stored encrypted; used only for your publish step"})

    def _delete_hf_token(self) -> None:
        user = self._require_user()
        with self.server.db.conn:
            self.server.db.conn.execute("DELETE FROM hf_tokens WHERE user_id=?", (user["id"],))
        self._send_json(200, {"ok": True})

    def _own_job(self, user: Any, job_id: str) -> Any:
        row = self.server.db.conn.execute(
            "SELECT * FROM jobs WHERE id=? AND user_id=?", (job_id, user["id"])
        ).fetchone()
        if row is None:
            raise ApiError(404, "job not found")
        return row

    def _job_view(self, row: Any, user: Any) -> dict[str, Any]:
        data = dict(row)
        data["markers"] = parse_markers(row["log_tail"] or "")
        try:
            data["metrics"] = json.loads(row["metrics_json"]) if row["metrics_json"] else None
        except ValueError:
            data["metrics"] = None
        data.pop("metrics_json", None)
        data["receipt"] = {
            "estimated_cost_cents": row["estimated_cost_cents"],
            "gpu_minutes": row["actual_gpu_minutes"],
            "llm_tokens": row["llm_tokens"],
            "total_cost_cents": row["total_cost_cents"],
            "balance_cents": user["balance_cents"],
        }
        return data

    def _get_job(self, job_id: str) -> None:
        user = self._require_user()
        self._send_json(200, {"job": self._job_view(self._own_job(user, job_id), user)})

    def _list_jobs(self) -> None:
        user = self._require_user()
        rows = self.server.db.conn.execute(
            "SELECT * FROM jobs WHERE user_id=? ORDER BY created_at DESC", (user["id"],)
        ).fetchall()
        self._send_json(200, {"jobs": [self._job_view(r, user) for r in rows]})

    def _job_artifacts(self, job_id: str) -> None:
        user = self._require_user()
        row = self._own_job(user, job_id)
        root = Path(row["artifact_dir"] or "")
        files = [str(p.relative_to(root)) for p in sorted(root.rglob("*")) if p.is_file()] if root.is_dir() else []
        self._send_json(200, {"artifacts": files})

    def _job_download(self, job_id: str, name: str) -> None:
        """MVP delivery: authenticated, ownership-checked file (swap for signed URLs in prod)."""
        user = self._require_user()
        row = self._own_job(user, job_id)
        root = Path(row["artifact_dir"] or "").resolve()
        target = (root / name).resolve()
        if root not in target.parents or not target.is_file():
            raise ApiError(404, "artifact not found")
        self._send_bytes(200, target.read_bytes(), "application/octet-stream")


def _lr_from(payload: dict[str, Any]) -> float:
    try:
        lr = float(payload.get("lr") or 0.0002)
    except (TypeError, ValueError):
        raise ApiError(400, "lr must be a number") from None
    if not 0.000001 <= lr <= 0.01:
        raise ApiError(400, "lr must be between 0.000001 and 0.01")
    return lr


def _safe_name(value: Any) -> str:
    name = str(value or "").strip()
    if not NAME_RE.match(name):
        raise ApiError(400, "model_name must be 1-64 chars: letters, digits, '.', '_' or '-'")
    return name


def main() -> None:
    server = make_server()
    cfg = server.cfg
    print(f"VibeML Studio on http://{cfg.host}:{cfg.port} (runner={cfg.runner_mode}, "
          f"engine={'ok' if engine_available(cfg) else 'MISSING at ' + str(cfg.engine_path)})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.worker.stop()
        server.server_close()


if __name__ == "__main__":
    main()
