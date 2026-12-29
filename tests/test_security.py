from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from twilio.request_validator import RequestValidator

from voicepilot.config import Settings
from voicepilot.security import (
    require_api_key,
    sign_payload,
    validate_twilio_signature,
    verify_signature,
)

URL = "https://example.test/webhooks/twilio/voice"


def _sig(token, params):
    return RequestValidator(token).compute_signature(URL, params)


def test_twilio_signature_valid_and_invalid():
    params = {"CallSid": "CA1", "From": "+15551230001", "To": "+15550100000"}
    assert validate_twilio_signature(URL, params, _sig("tok", params), "tok") is True
    assert validate_twilio_signature(URL, params, "bad", "tok") is False


def test_twilio_signature_fails_closed_without_token():
    params = {"CallSid": "CA1"}
    assert validate_twilio_signature(URL, params, "anything", "") is False


def test_hmac_sign_and_verify():
    body = b'{"event":"call.completed"}'
    sig = sign_payload("s3cret", body)
    assert verify_signature("s3cret", body, sig) is True
    assert verify_signature("s3cret", body + b" ", sig) is False


def _request(admin_api_key: str) -> Request:
    settings = Settings(_env_file=None, admin_api_key=admin_api_key)  # pyright: ignore[reportCallIssue]
    app = SimpleNamespace(state=SimpleNamespace(settings=settings))
    return Request({"type": "http", "app": app})


def _assert_401(exc_info: pytest.ExceptionInfo[HTTPException]) -> None:
    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "invalid api key"


def test_require_api_key_rejects_missing_header():
    with pytest.raises(HTTPException) as exc_info:
        require_api_key(_request("dev-admin-key"), x_api_key=None)
    _assert_401(exc_info)


def test_require_api_key_rejects_wrong_header():
    with pytest.raises(HTTPException) as exc_info:
        require_api_key(_request("dev-admin-key"), x_api_key="wrong-key")
    _assert_401(exc_info)


def test_require_api_key_rejects_empty_configured_key():
    for provided in (None, "", "dev-admin-key", "anything"):
        with pytest.raises(HTTPException) as exc_info:
            require_api_key(_request(""), x_api_key=provided)
        _assert_401(exc_info)


def test_require_api_key_accepts_matching_header():
    assert require_api_key(_request("dev-admin-key"), x_api_key="dev-admin-key") is None
