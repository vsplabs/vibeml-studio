"""Google OAuth2 (authorization-code flow), stdlib only.

Real mode: exchange the code at Google's token endpoint (client secret stays
server-side), then call userinfo with the access token — identity is taken
from Google's servers over TLS, never from an unverified id_token claim.
Mock mode (local/tests, GOOGLE_PROVIDER=mock or auto-without-keys): the code
is `mock:<email>` and userinfo is synthesized. Never enable mock in prod:
GOOGLE_PROVIDER=google requires GOOGLE_CLIENT_ID/SECRET.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Any, Protocol

from vibeml_hosted.config import Config

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
SCOPES = "openid email profile"


class GoogleProvider(Protocol):
    name: str

    def userinfo(self, code: str, redirect_uri: str) -> dict[str, Any]:
        ...


class MockGoogleProvider:
    name = "mock"

    def userinfo(self, code: str, redirect_uri: str) -> dict[str, Any]:
        if not code.startswith("mock:"):
            raise ValueError("mock provider expects a code of the form 'mock:<email>'")
        email = code[len("mock:"):].strip().lower()
        if "@" not in email or "." not in email.split("@")[-1]:
            raise ValueError("mock provider code carries an invalid email")
        return {"sub": f"mock-{email}", "email": email, "name": email.split("@")[0],
                "email_verified": True}


class RealGoogleProvider:
    name = "google"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def userinfo(self, code: str, redirect_uri: str) -> dict[str, Any]:
        form = urllib.parse.urlencode({
            "code": code,
            "client_id": self.cfg.google_client_id,
            "client_secret": self.cfg.google_client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }).encode()
        req = urllib.request.Request(
            TOKEN_URL, data=form, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            tokens = json.loads(resp.read().decode())
        access_token = str(tokens.get("access_token") or "")
        if not access_token:
            raise ValueError("Google token exchange returned no access token")
        info_req = urllib.request.Request(
            USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}
        )
        with urllib.request.urlopen(info_req, timeout=30) as resp:
            info = json.loads(resp.read().decode())
        if not info.get("email") or info.get("email_verified") is not True:
            raise ValueError("Google account email is missing or unverified")
        return info


def get_google_provider(cfg: Config) -> GoogleProvider:
    if cfg.google_provider == "mock":
        return MockGoogleProvider()
    if cfg.google_provider == "google" or (
        cfg.google_provider == "auto" and cfg.google_client_id and cfg.google_client_secret
    ):
        if not (cfg.google_client_id and cfg.google_client_secret):
            raise ValueError("GOOGLE_PROVIDER=google requires GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET")
        return RealGoogleProvider(cfg)
    return MockGoogleProvider()


def build_authorize_url(cfg: Config, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": cfg.google_client_id or "mock-client-id.apps.googleusercontent.com",
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"
