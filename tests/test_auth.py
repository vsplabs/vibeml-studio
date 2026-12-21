"""Auth: signup grant, duplicate, login, session protection, hashed passwords."""

from __future__ import annotations


def test_signup_grants_five_dollar_starter_pool(client):
    status, data, _ = client.request("POST", "/api/auth/signup",
                                     {"email": "New@Example.com", "password": "password123"})
    assert status == 201
    assert data["user"]["balance_cents"] == 500  # $5.00
    assert data["user"]["email"] == "new@example.com"
    assert data["token"]


def test_duplicate_and_weak_password_rejected(client):
    client.signup()
    status, _, _ = client.request("POST", "/api/auth/signup",
                                  {"email": "a@example.com", "password": "password123"})
    assert status == 409
    status, _, _ = client.request("POST", "/api/auth/signup",
                                  {"email": "b@example.com", "password": "short"})
    assert status == 400


def test_login_and_me(client):
    token = client.signup()
    status, _, _ = client.request("GET", "/api/me", token=token)
    assert status == 200
    status, data, _ = client.request("POST", "/api/auth/login",
                                     {"email": "a@example.com", "password": "password123"})
    assert status == 200 and data["token"] != token
    status, _, _ = client.request("POST", "/api/auth/login",
                                  {"email": "a@example.com", "password": "wrong-password"})
    assert status == 401
    status, _, _ = client.request("GET", "/api/me")
    assert status == 401


def test_password_never_stored_in_plaintext(client, server):
    client.signup(password="hunter2-password")
    row = server.db.conn.execute("SELECT password_hash, password_salt FROM users").fetchone()
    assert "hunter2" not in row["password_hash"] and "hunter2" not in row["password_salt"]
    assert len(row["password_salt"]) == 32
