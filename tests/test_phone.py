"""Tests for E.164 phone normalization (Global Constraint)."""

import pytest

from voicepilot.phone import normalize_phone


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("(305) 555-0123", "+13055550123"),
        ("3055550123", "+13055550123"),
        ("+1 305 555 0123", "+13055550123"),
        ("13055550123", "+13055550123"),
        ("+13055550123", "+13055550123"),
        ("  305.555.0123  ", "+13055550123"),
        ("+44 20 7946 0958", "+442079460958"),
        ("02079460958", "+02079460958"),
        ("+12345678", "+12345678"),
        ("123456789012345", "+123456789012345"),
    ],
)
def test_normalize_phone_valid(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "abc",
        "",
        "   ",
        None,
        "123",
        "1234567",
        "+1234567",
        "+1234567890123456",
        "1234567890123456",
        "+",
    ],
)
def test_normalize_phone_invalid(raw):
    assert normalize_phone(raw) is None
