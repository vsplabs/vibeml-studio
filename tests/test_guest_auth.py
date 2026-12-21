"""Beta guest access: silent free account, no login asked, data isolated."""

from __future__ import annotations


def test_guest_endpoint_creates_free_account(client):
    status, data, _ = client.request("POST", "/api/auth/guest")
    assert status == 201, data
    assert data["user"]["auth_provider"] == "guest"
    assert data["user"]["email"].endswith("@beta.local")
    assert data["user"]["balance_cents"] == 500  # free starter pool
    status, me, _ = client.request("GET", "/api/me", token=data["token"])
    assert status == 200 and me["user"]["id"] == data["user"]["id"]


def test_guests_are_isolated(client):
    _, g1, _ = client.request("POST", "/api/auth/guest")
    _, g2, _ = client.request("POST", "/api/auth/guest")
    assert g1["user"]["id"] != g2["user"]["id"]
    status, uploaded, _ = client.upload(g1["token"], n=20)
    assert status == 201, uploaded
    status, _, _ = client.request("GET", f"/api/datasets/{uploaded['dataset_id']}", token=g2["token"])
    assert status == 404  # another guest cannot see g1's dataset
