"""Credit math + insufficient-balance behaviour (mock provider/GPU)."""

from __future__ import annotations

from vibeml_hosted import credits
from vibeml_hosted.config import Config


def test_a30_gpu_pricing_uses_engine_list_price(cfg: Config):
    # A30 = ₹38.88/hr (planner). 60 min -> 38.88/83.5 * 1.4 markup = $0.6519 -> 66c
    assert credits.gpu_inr_per_hour("A30") == 38.88 or abs(credits.gpu_inr_per_hour("A30") - 38.88) < 0.01
    assert credits.gpu_cost_cents(60, "A30", cfg) == 66
    assert credits.gpu_cost_cents(30, "A30", cfg) == 33
    assert credits.gpu_cost_cents(0, "A30", cfg) == 0


def test_llm_token_pricing(cfg: Config):
    assert credits.llm_cost_cents(1000, cfg) == 1 and credits.llm_cost_cents(0, cfg) == 0
    assert credits.llm_cost_cents(1_000_000, cfg) == 200


def test_goal_guidance_charges_mock_llm_tokens(client, server):
    token = client.signup()
    status, data, _ = client.upload(token, n=20, goal="be a pirate support agent")
    assert status == 201, data
    assert data["llm_tokens"] > 0 and "Mock guidance" in data["llm_suggestion"]
    expected = 500 - credits.llm_cost_cents(data["llm_tokens"], server.cfg)
    assert data["balance_cents"] == expected
    _, credits_data, _ = client.request("GET", "/api/credits", token=token)
    kinds = [e["kind"] for e in credits_data["ledger"]]
    assert kinds[0] == "llm_charge" and "grant" in kinds


def test_insufficient_balance_blocks_job(client, server):
    token = client.signup()
    _, uploaded, _ = client.upload(token, n=20)
    with server.db.conn:
        server.db.conn.execute("UPDATE users SET balance_cents=1")
    status, data, _ = client.request(
        "POST", "/api/jobs", {"dataset_id": uploaded["dataset_id"], "model_name": "m1"}, token)
    assert status == 402, data
