"""Shared fixtures: ephemeral server + stdlib HTTP client (no deps beyond pytest)."""

from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from vibeml_hosted.app import make_server
from vibeml_hosted.config import Config


class Client:
    def __init__(self, port: int) -> None:
        self.port = port

    def request(self, method: str, path: str, body=None, token: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        resp = conn.getresponse()
        raw = resp.read().decode()
        conn.close()
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {"raw": raw}
        return resp.status, data, dict(resp.getheaders())

    def signup(self, email="a@example.com", password="password123"):
        status, data, _ = self.request("POST", "/api/auth/signup", {"email": email, "password": password})
        assert status == 201, data
        return data["token"]

    def upload(self, token, n=20, goal="", filename="data.jsonl", **extra):
        rows = [
            {"messages": [{"role": "user", "content": f"question number {i}"},
                          {"role": "assistant", "content": f"helpful answer {i} with enough words"}]}
            for i in range(n)
        ]
        body = {"filename": filename,
                "content_text": "".join(json.dumps(r) + "\n" for r in rows), "goal": goal, **extra}
        return self.request("POST", "/api/datasets", body, token)


@pytest.fixture()
def cfg(tmp_path: Path) -> Config:
    engine = Path(__file__).resolve().parents[2] / "model-train-agent"
    return Config(
        host="127.0.0.1", port=0, db_path=tmp_path / "test.db", data_dir=tmp_path / "data",
        engine_path=engine, secret_key="test-secret-key", runner_mode="mock",
        autostart_worker=False, mock_gpu_minutes=30.0, starter_grant_cents=500,
    )


@pytest.fixture()
def server(cfg):
    srv = make_server(cfg)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def client(server) -> Client:
    return Client(server.server_address[1])
