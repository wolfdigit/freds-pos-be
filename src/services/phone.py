from __future__ import annotations

import re
from typing import Optional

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


def _is_digit(ch: str) -> bool:
    return ch.isascii() and ch.isdigit()


def validate_phone_format(value: str) -> None:
    """Reject phone strings with disallowed characters. + only allowed at index 0."""
    if not value or not value.strip():
        raise BusinessException(
            status_code=422,
            code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
            message="電話為必填",
        )
    text = value.strip()
    for index, ch in enumerate(text):
        if ch == "+":
            if index != 0:
                raise BusinessException(
                    status_code=422,
                    code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
                    message="電話格式不正確",
                )
            continue
        if ch in " -()" or ch == "\u3000" or ch in "（）－":
            continue
        if _is_digit(ch) or ch in "０１２３４５６７８９":
            continue
        raise BusinessException(
            status_code=422,
            code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
            message="電話格式不正確",
        )


def normalize_phone(value: str) -> str:
    """
  Search/dedup key: fullwidth → halfwidth, strip spaces/hyphens/parentheses;
  +886 / +886(0) prefixes become Taiwan domestic (leading 0); other +CC kept.
    """
    text = value.strip().translate(_FULLWIDTH_TO_HALFWIDTH)
    compact = _STRIP_SEPARATORS.sub("", text)
    if compact.startswith("+886"):
        rest = compact[4:]
        if rest.startswith("0"):
            rest = rest[1:]
        return f"0{rest}"
    return compact


def trim_display_phone(value: str) -> str:
    return value.strip()


__all__ = ["normalize_phone", "trim_display_phone", "validate_phone_format"]