from twilio.request_validator import RequestValidator

from voicepilot.security import sign_payload, validate_twilio_signature, verify_signature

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
