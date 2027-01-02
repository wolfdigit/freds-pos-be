from __future__ import annotations

import re

from src.core.exceptions import BusinessException
from src.schemas.common import BusinessErrorCode

_FULLWIDTH_TO_HALFWIDTH = str.maketrans(
    {
        "０": "0",
        "１": "1",
        "２": "2",
        "３": "3",
        "４": "4",
        "５": "5",
        "６": "6",
        "７": "7",
        "８": "8",
        "９": "9",
        "＋": "+",
        "－": "-",
        "（": "(",
        "）": ")",
        "\u3000": " ",
    }
)

_STRIP_SEPARATORS = re.compile(r"[\s\-()]+")


def to_halfwidth_phone(value: str) -> str:
    """Convert fullwidth digits and the mapped punctuation to halfwidth."""
    return value.translate(_FULLWIDTH_TO_HALFWIDTH)


def validate_phone_format(value: str) -> None:
    """Reject phone strings with disallowed characters. + only allowed at index 0.

    Fullwidth digits and ＋－（） are converted to halfwidth first. Any Unicode
    whitespace, including NBSP, is treated like a space.
    """
    if not value or not value.strip():
        raise BusinessException(
            status_code=422,
            code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
            message="電話為必填",
        )
    text = to_halfwidth_phone(value).strip()
    if not text:
        raise BusinessException(
            status_code=422,
            code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
            message="電話為必填",
        )
    for index, ch in enumerate(text):
        if ch == "+":
            if index != 0:
                raise BusinessException(
                    status_code=422,
                    code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
                    message="電話格式不正確",
                )
            continue
        if ch.isspace() or ch in "-()":
            continue
        if ch.isascii() and ch.isdigit():
            continue
        raise BusinessException(
            status_code=422,
            code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
            message="電話格式不正確",
        )


def normalize_phone(value: str) -> str:
    """
    Search/dedup key: fullwidth → halfwidth, strip Unicode whitespace/hyphens/parentheses;
    +886 / +886(0) prefixes become Taiwan domestic (leading 0); other +CC kept.
    """
    text = to_halfwidth_phone(value.strip())
    compact = _STRIP_SEPARATORS.sub("", text)
    if compact.startswith("+886"):
        rest = compact[4:]
        if rest.startswith("0"):
            rest = rest[1:]
        return f"0{rest}"
    return compact


def normalize_phone_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    if not value.strip():
        return None
    return normalize_phone(value) or None


def trim_display_phone(value: str) -> str:
    return value.strip()


__all__ = [
    "normalize_phone",
    "normalize_phone_or_none",
    "to_halfwidth_phone",
    "trim_display_phone",
    "validate_phone_format",
]
