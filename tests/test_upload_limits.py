"""Upload limits + audit/split on the happy path."""

from __future__ import annotations

import json


def _rows(n, pad=""):
    return "".join(json.dumps({"messages": [
        {"role": "user", "content": f"q{i} {pad}"},
        {"role": "assistant", "content": f"answer {i} with enough words {pad}"}]}) + "\n" for i in range(n))


def test_valid_upload_audits_and_splits_group_safe(client):
    token = client.signup()
    status, data, _ = client.upload(token, n=20)
    assert status == 201, data
    assert data["samples"] == 20
    assert data["audit"]["samples"] == 20
    assert data["split"]["group_overlap"] == 0  # leakage guarantee from the engine
    assert data["plan"] is not None and data["plan"]["gpu"] == "A30"


def test_csv_upload_converts_and_audits(client):
    token = client.signup()
    csv_text = "text,label\n" + "".join(
        f"comment number {i} with enough words,safe\n" for i in range(20)
    )
    status, data, _ = client.request("POST", "/api/datasets",
                                     {"filename": "data.csv", "content_text": csv_text}, token)
    assert status == 201, data
    assert data["convert_report"]["input_format"] == "csv"
    assert data["convert_report"]["mode"] == "classification"
    assert data["samples"] == 20
    assert data["audit"]["labels"] == {"safe": 20}
    assert data["split"]["group_overlap"] == 0


def test_invalid_chatml_and_txt_rejected(client):
    token = client.signup()
    status, _, _ = client.request("POST", "/api/datasets",
                                  {"filename": "x.txt", "content_text": "hello"}, token)
    assert status == 400
    status, data, _ = client.request("POST", "/api/datasets",
                                     {"filename": "x.jsonl", "content_text": '{"nope": 1}\nnot-json\n'}, token)
    assert status == 400 and "messages" in data["error"]


def test_oversize_upload_rejected(client, cfg, monkeypatch):
    cfg.max_upload_mb = 1  # tier cap reads min(50, cfg) in credits.tier_for via cfg object? server holds same cfg
    token = client.signup()
    big = _rows(4000, pad="x" * 400)
    status, data, _ = client.request("POST", "/api/datasets",
                                     {"filename": "big.jsonl", "content_text": big}, token)
    assert status == 413, data.get("error")
