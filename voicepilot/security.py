"""Security helpers: Twilio request signatures, HMAC payload signing and API keys."""

import hashlib
import hmac
from collections.abc import Mapping

from fastapi import Header, HTTPException, Request
from twilio.request_validator import RequestValidator


def validate_twilio_signature(
    url: str, params: Mapping[str, str], signature: str, auth_token: str
) -> bool:
    """Validate an ``X-Twilio-Signature`` header; fail closed without an auth token."""
    if not auth_token:
        return False
    return bool(RequestValidator(auth_token).validate(url, dict(params), signature))


def sign_payload(secret: str, body: bytes) -> str:
    """Return the hex HMAC-SHA256 signature of ``body`` keyed with ``secret``."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    """Check ``signature`` against the HMAC-SHA256 of ``body`` in constant time."""
    expected = sign_payload(secret, body)
    return hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8"))


def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """FastAPI dependency enforcing the admin ``X-API-Key`` header."""
    key = request.app.state.settings.admin_api_key
    provided = x_api_key or ""
    if not key or not hmac.compare_digest(provided.encode("utf-8"), key.encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid api key")
