"""US phone numbers."""

import re
from typing import Optional

TOLL_FREE = {"800", "822", "833", "844", "855", "866", "877", "888"}


def normalize(raw: Optional[str]) -> Optional[str]:
    """'+13055550123' from any common US format, or None if it isn't a US number."""
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+") and not digits.startswith("1"):
        return None
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if not re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", digits):
        return None
    return "+1" + digits


def is_toll_free(phone: str) -> bool:
    return phone[2:5] in TOLL_FREE


def pretty(phone: str) -> str:
    return f"({phone[2:5]}) {phone[5:8]}-{phone[8:]}" if len(phone) == 12 else phone
