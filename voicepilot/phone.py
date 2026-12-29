"""Phone number normalization to E.164 (Global Constraint)."""

from __future__ import annotations

DIGITS = "0123456789"
MIN_E164_DIGITS = 8
MAX_E164_DIGITS = 15


def normalize_phone(raw: str | None) -> str | None:
    """Return an E.164 phone number, or ``None`` when ``raw`` is not a valid number.

    Rules:
    - strip whitespace; keep only digits and a leading ``+`` when present;
    - leading ``+``: 8-15 digits -> ``"+" + digits``;
    - digits only: 10 digits -> ``"+1" + digits``; 11 digits starting with ``"1"`` ->
      ``"+" + digits``; 8-15 digits -> ``"+" + digits``;
    - anything else -> ``None``.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    has_plus = text.startswith("+")
    digits = "".join(ch for ch in text if ch in DIGITS)
    if has_plus:
        if MIN_E164_DIGITS <= len(digits) <= MAX_E164_DIGITS:
            return "+" + digits
        return None
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if MIN_E164_DIGITS <= len(digits) <= MAX_E164_DIGITS:
        return "+" + digits
    return None
