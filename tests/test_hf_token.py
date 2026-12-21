"""HF token lifecycle: only at publish, encrypted at rest, deleted after publish."""

from __future__ import annotations

from vibeml_hosted.config import Config
from vibeml_hosted.crypto import decrypt_text, encrypt_text
from vibeml_hosted.engine import org_repo

FAKE_TOKEN = "hf_" + "a" * 32


def test_crypto_roundtrip():
    stored = encrypt_text("hf_secret_value", "k")
    assert "hf_secret" not in stored
    assert decrypt_text(stored, "k") == "hf_secret_value"


def test_org_repo_naming(cfg: Config):
    assert org_repo(cfg, "my model!") == "vibeml-users/my-model"


def test_signup_does_not_store_hf_token(client, server):
    status, _, _ = client.request("POST", "/api/auth/signup",
                                  {"email": "x@example.com", "password": "password123", "hf_token": FAKE_TOKEN})
    assert status == 201
    assert server.db.conn.execute("SELECT COUNT(*) c FROM hf_tokens").fetchone()["c"] == 0


def test_user_token_publish_encrypts_then_deletes(client, server):
    token = client.signup()
    _, uploaded, _ = client.upload(token, n=20)
    status, job, _ = client.request("POST", "/api/jobs", {
        "dataset_id": uploaded["dataset_id"], "model_name": "pub1",
        "publish_hf": "user", "hf_token": FAKE_TOKEN, "hf_repo": "me/pub1"}, token)
    assert status == 201, job
    assert job["hf_mode"] == "user_token" and job["hf_repo"] == "me/pub1"
    row = server.db.conn.execute("SELECT encrypted_token FROM hf_tokens").fetchone()
    assert FAKE_TOKEN not in row["encrypted_token"]
    assert decrypt_text(row["encrypted_token"], server.cfg.secret_key) == FAKE_TOKEN

    server.worker.run_once(job["job_id"])
    assert server.db.conn.execute("SELECT COUNT(*) c FROM hf_tokens").fetchone()["c"] == 0


def test_org_publish_requires_configured_org_token(client, server):
    token = client.signup()  # cfg.hf_org_token is empty in tests
    _, uploaded, _ = client.upload(token, n=20)
    status, data, _ = client.request("POST", "/api/jobs", {
        "dataset_id": uploaded["dataset_id"], "model_name": "org1", "publish_hf": "org"}, token)
    assert status == 400 and "download" in data["error"]


def test_invalid_hf_token_rejected(client):
    token = client.signup()
    status, _data, _ = client.request("POST", "/api/hf-token", {"token": "short"}, token)
    assert status == 400
