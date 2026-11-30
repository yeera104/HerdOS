import base64
import functools
import hashlib
import hmac
import json
import os
import time


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def create_token(username: str, role: str) -> str:
    secret = os.getenv("HERDOS_JWT_SECRET", "")
    if len(secret) < 32:
        raise RuntimeError("HERDOS_JWT_SECRET must contain at least 32 characters")
    now = int(time.time())
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps({
        "sub": username,
        "role": role,
        "iat": now,
        "exp": now + 8 * 60 * 60,
    }, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(signature)}"


def decode_token(token: str) -> dict | None:
    secret = os.getenv("HERDOS_JWT_SECRET", "")
    if len(secret) < 32:
        return None
    try:
        header, payload, signature = token.split(".")
        signing_input = f"{header}.{payload}".encode("ascii")
        expected = _b64(hmac.new(secret.encode(), signing_input, hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        decoded_header = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if decoded_header.get("alg") != "HS256" or claims.get("exp", 0) <= int(time.time()):
            return None
        return claims
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def verify_admin(username: str, password: str) -> bool:
    configured_username = os.getenv("HERDOS_ADMIN_USERNAME", "").strip().lower()
    configured_password = os.getenv("HERDOS_ADMIN_PASSWORD", "")
    if not configured_username or not configured_password:
        return False
    return hmac.compare_digest(username.strip().lower(), configured_username) and _verify_password(
        password, configured_password, os.getenv("HERDOS_PASSWORD_SALT", "HerdOS-password-v1")
    )


@functools.lru_cache(maxsize=8)
def _configured_password_hash(password: str, salt: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 310_000)


def _verify_password(candidate: str, configured: str, salt: str) -> bool:
    candidate_hash = hashlib.pbkdf2_hmac("sha256", candidate.encode("utf-8"), salt.encode("utf-8"), 310_000)
    return hmac.compare_digest(candidate_hash, _configured_password_hash(configured, salt))
