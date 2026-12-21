"""Password hashing, session tokens, and at-rest encryption for user HF tokens.

Stdlib-only so the MVP runs anywhere. The token cipher is an HMAC-authenticated
nonce stream derived from VIBEML_SECRET_KEY (swap for Fernet/KMS in prod);
it guarantees the plaintext token never sits in the DB or logs.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets

_ITERATIONS = 200_000
_TOKEN_RE = re.compile(r"\s*(hf_[A-Za-z0-9]{20,}|[A-Za-z0-9_\-]{20,})\s*")


def hash_password(password: str) -> tuple[str, str]:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITERATIONS)
    return digest.hex(), salt


def verify_password(password: str, expected_hex: str, salt_hex: str) -> bool:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), _ITERATIONS)
    return hmac.compare_digest(digest.hex(), expected_hex)


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = b""
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        counter += 1
    return out[:length]


def encrypt_text(plaintext: str, secret: str) -> str:
    key = _key(secret)
    nonce = os.urandom(16)
    data = plaintext.encode()
    cipher = bytes(b ^ k for b, k in zip(data, _keystream(key, nonce, len(data)), strict=True))
    tag = hmac.new(key, nonce + cipher, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(nonce + tag.encode() + cipher).decode()


def decrypt_text(stored: str, secret: str) -> str:
    key = _key(secret)
    raw = base64.urlsafe_b64decode(stored.encode())
    nonce, tag, cipher = raw[:16], raw[16:80], raw[80:]
    expected = hmac.new(key, nonce + cipher, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, tag.decode()):
        raise ValueError("stored token failed integrity check")
    plain = bytes(b ^ k for b, k in zip(cipher, _keystream(key, nonce, len(cipher)), strict=True))
    return plain.decode()


def looks_like_hf_token(value: str) -> bool:
    """Fine-grained tokens start hf_; legacy tokens are long opaque strings."""
    return bool(_TOKEN_RE.fullmatch(value or "") and len(value.strip()) >= 20)


def redact(text: str) -> str:
    try:
        from vsptrainagents.security import redact_secrets

        return redact_secrets(text or "")
    except Exception:  # noqa: BLE001 - engine optional at import time
        return re.sub(r"(hf_|sk-)[A-Za-z0-9_\-]{8,}", "[REDACTED]", text or "")
