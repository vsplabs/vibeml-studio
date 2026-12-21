"""Google sign-in: mock OAuth flow, starter grant, linking, state CSRF check."""

from __future__ import annotations

import http.client
import urllib.parse


def _raw(port, path, cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Cookie": cookie} if cookie else {}
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    body = resp.read().decode()
    hdrs = dict(resp.getheaders())
    cookies = [v for k, v in resp.getheaders() if k.lower() == "set-cookie"]
    hdrs["Set-Cookie"] = "\n".join(cookies)  # dict() above keeps only the last Set-Cookie
    conn.close()
    return resp.status, hdrs, body


def _cookie_line(headers, name):
    for line in headers["Set-Cookie"].splitlines():
        if line.startswith(f"{name}="):
            return line.split(";", 1)[0]
    raise AssertionError(f"no {name} cookie in {headers['Set-Cookie']}")


def _start_google(client):
    # Mock mode: a LOCAL account chooser, never a redirect to real Google
    # (a placeholder client_id there is Google error 401 invalid_client).
    status, headers, body = _raw(client.port, "/api/auth/google")
    assert status == 200 and "/api/auth/google/mock" in body and "local mock" in body, headers
    state_cookie = _cookie_line(headers, "vibeml_oauth_state")
    state = state_cookie.split("=", 1)[1]
    return state, state_cookie


def _mock_submit(client, state, cookie, email):
    qs = urllib.parse.urlencode({"email": email, "state": state})
    return _raw(client.port, f"/api/auth/google/mock?{qs}", cookie=cookie)


def _callback(client, state, cookie, code):
    qs = urllib.parse.urlencode({"code": code, "state": state})
    return _raw(client.port, f"/api/auth/google/callback?{qs}", cookie=cookie)


def test_google_start_shows_local_mock_chooser(client):
    state, cookie_header = _start_google(client)
    assert state and cookie_header.startswith("vibeml_oauth_state=")
    # Submitting the chooser lands on the callback with a mock:<email> code.
    status, headers, _ = _mock_submit(client, state, cookie_header, "chooser@example.com")
    assert status == 302 and "mock%3Achooser%40example.com" in headers["Location"]


def test_google_mock_signin_creates_user_with_starter_grant(client, server):
    state, cookie = _start_google(client)
    status, headers, _ = _callback(client, state, cookie, "mock:Person@Example.com")
    assert status == 302 and headers["Location"] == "/"
    session = _cookie_line(headers, "vibeml_session")
    # Session cookie authenticates /api/me
    status, _, body = _raw(client.port, "/api/me", cookie=session)
    assert status == 200 and "person@example.com" in body
    row = server.db.conn.execute("SELECT balance_cents, auth_provider, google_sub FROM users").fetchone()
    assert row["balance_cents"] == 500  # starter grant, exactly once
    assert row["auth_provider"] == "google" and row["google_sub"] == "mock-person@example.com"


def test_google_repeat_signin_no_double_grant(client, server):
    token = client.signup("dup@example.com")
    before = server.db.conn.execute("SELECT balance_cents FROM users").fetchone()["balance_cents"]
    assert before == 500
    _ = token
    state, cookie = _start_google(client)
    status, _, _ = _callback(client, state, cookie, "mock:dup@example.com")
    assert status == 302
    after = server.db.conn.execute("SELECT balance_cents FROM users").fetchone()["balance_cents"]
    assert after == 500
    count = server.db.conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    assert count == 1  # linked to the password account, not a duplicate


def test_google_bad_state_and_bad_code_rejected(client, server):
    state, cookie = _start_google(client)
    status, headers, _ = _callback(client, "wrong-state", cookie, "mock:x@example.com")
    assert status == 302 and "auth_error=invalid_state" in headers["Location"]
    assert server.db.conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"] == 0

    state, cookie = _start_google(client)
    status, headers, _ = _callback(client, state, cookie, "not-a-mock-code")
    assert status == 302 and "auth_error=google_failed" in headers["Location"]


def test_google_state_is_one_time(client):
    state, cookie = _start_google(client)
    status, _, _ = _callback(client, state, cookie, "mock:once@example.com")
    assert status == 302
    status, headers, _ = _callback(client, state, cookie, "mock:once@example.com")
    assert "auth_error=invalid_state" in headers["Location"]


def test_health_reports_google_mode_mock(client):
    status, data, _ = client.request("GET", "/api/health")
    assert status == 200 and data["google_mode"] == "mock"
