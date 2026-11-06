"""The one phone helper the GPT-Live bridge uses: masking a number for traces."""

from __future__ import annotations


class PhoneError(RuntimeError):
    pass


def masked(phone: str) -> str:
    digits = phone.strip()
    return digits[:3] + "*" * max(0, len(digits) - 7) + digits[-4:] if len(digits) > 7 else "***"
