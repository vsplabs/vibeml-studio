"""End-to-end mock job: RemoteTrainingJob lifecycle, markers, receipt, retention."""

from __future__ import annotations

from pathlib import Path


def _queue_job(client, token, model="m1", **extra):
    _, uploaded, _ = client.upload(token, n=20)
    payload = {"dataset_id": uploaded["dataset_id"], "model_name": model}
    payload.update(extra)
    status, job, _ = client.request("POST", "/api/jobs", payload, token)
    assert status == 201, job
    return uploaded, job


def test_job_lr_is_stored_and_returned(client):
    token = client.signup()
    _uploaded, queued = _queue_job(client, token, lr=0.001)
    _status, data, _ = client.request("GET", f"/api/jobs/{queued['job_id']}", token=token)
    assert data["job"]["lr"] == 0.001


def test_invalid_lr_rejected(client):
    token = client.signup()
    _, uploaded, _ = client.upload(token, n=20)
    status, data, _ = client.request(
        "POST", "/api/jobs",
        {"dataset_id": uploaded["dataset_id"], "model_name": "bad-lr", "lr": 5}, token)
    assert status == 400 and "lr" in data["error"]


def test_job_state_transitions_and_receipt(client, server):
    token = client.signup()
    _uploaded, queued = _queue_job(client, token)
    job_id = queued["job_id"]

    _status, data, _ = client.request("GET", f"/api/jobs/{job_id}", token=token)
    assert data["job"]["status"] == "queued"  # worker autostart off in tests

    result = server.worker.run_once(job_id)
    assert result["status"] == "succeeded"

    _, data, _ = client.request("GET", f"/api/jobs/{job_id}", token=token)
    job = data["job"]
    assert job["status"] == "succeeded"
    # Persona contract markers, parsed from the engine log_tail
    assert job["markers"]["train_start"] is True
    assert len(job["markers"]["epochs"]) == 3
    assert job["markers"]["success"] is True
    assert "passed" in job["markers"]["eval_gate"]
    # Eval-gate receipt (metrics.json) travels with the job
    assert job["metrics"]["tuned_eval_loss"] == 0.4
    assert job["receipt"]["gpu_minutes"] == 30.0  # simulated mock minutes
    assert job["receipt"]["total_cost_cents"] == 33  # 30 min A30 at cfg pricing
    # Hold was placed, then settled; balance = $5 - actual
    _, me, _ = client.request("GET", "/api/me", token=token)
    assert me["user"]["balance_cents"] == 500 - 33
    _, credits_data, _ = client.request("GET", "/api/credits", token=token)
    kinds = [e["kind"] for e in credits_data["ledger"]]
    assert "hold" in kinds and "gpu_settlement" in kinds


def test_artifacts_downloadable(client, server):
    token = client.signup()
    _, queued = _queue_job(client, token)
    server.worker.run_once(queued["job_id"])
    _, data, _ = client.request("GET", f"/api/jobs/{queued['job_id']}/artifacts", token=token)
    assert "model.gguf" in data["artifacts"] and "metrics.json" in data["artifacts"]
    status, body, _ = client.request("GET", f"/api/jobs/{queued['job_id']}/download/model.gguf", token=token)
    assert status == 200 and body == {"raw": "mock-gguf-q4_k_m"}
    # Cross-user access is refused
    other = client.signup("other@example.com")
    status, _, _ = client.request("GET", f"/api/jobs/{queued['job_id']}", token=other)
    assert status == 404


def test_dataset_deleted_after_job_by_default_retention(client, server):
    token = client.signup()
    uploaded, queued = _queue_job(client, token)
    dataset_id = uploaded["dataset_id"]
    row = server.db.conn.execute("SELECT train_path FROM datasets WHERE id=?", (dataset_id,)).fetchone()
    train_path = Path(row["train_path"])
    assert train_path.is_file()
    server.worker.run_once(queued["job_id"])
    row = server.db.conn.execute(
        "SELECT status, train_path FROM datasets WHERE id=?", (dataset_id,)).fetchone()
    assert row["status"] == "deleted" and row["train_path"] is None
    assert not train_path.is_file()


def test_receipt_total_counts_llm_cents_not_tokens(client, server):
    from vibeml_hosted import credits

    token = client.signup()
    _, uploaded, _ = client.upload(token, n=20, goal="be helpful")
    status, queued, _ = client.request(
        "POST", "/api/jobs", {"dataset_id": uploaded["dataset_id"], "model_name": "m2"}, token)
    assert status == 201, queued
    server.worker.run_once(queued["job_id"])
    _, data, _ = client.request("GET", f"/api/jobs/{queued['job_id']}", token=token)
    expected = 33 + credits.llm_cost_cents(uploaded["llm_tokens"], server.cfg)
    assert data["job"]["receipt"]["total_cost_cents"] == expected
    _, me, _ = client.request("GET", "/api/me", token=token)
    assert me["user"]["balance_cents"] == 500 - expected


def test_concurrent_job_cap(client, server):
    token = client.signup()
    _, _ = _queue_job(client, token, model="first")
    _, uploaded2, _ = client.upload(token, n=20)
    status, data, _ = client.request(
        "POST", "/api/jobs", {"dataset_id": uploaded2["dataset_id"], "model_name": "second"}, token)
    assert status == 429, data
