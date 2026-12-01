"""Shared CSV download format for the list exports.

UTF-8 with BOM, Traditional Chinese headers, Asia/Taipei timestamps, and CSV-injection
escaping. Pagination is the caller's concern; this module only formats rows.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone
from typing import Iterable, Iterator, Sequence
from urllib.parse import quote
from zoneinfo import ZoneInfo

from starlette.responses import StreamingResponse

TAIPEI = ZoneInfo("Asia/Taipei")
BOM = "\ufeff"
_NEGATIVE_NUMBER = re.compile(r"^-\d+(\.\d+)?$")
_DANGEROUS_PREFIX = set("=+-@")


def sanitize_cell(value: object) -> str:
    """Prefix formula-like cells with one quote. Plain negative numbers stay numeric."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in _DANGEROUS_PREFIX and not _NEGATIVE_NUMBER.fullmatch(text):
        return "'" + text
    return text


def undo_injection_escape(value: str) -> str:
    """Inverse of sanitize_cell, for a file that is edited and imported again.

    Strips one leading apostrophe only when this module would have added it.
    """
    if (
        value.startswith("'")
        and len(value) > 1
        and value[1] in _DANGEROUS_PREFIX
        and not _NEGATIVE_NUMBER.fullmatch(value[1:])
    ):
        return value[1:]
    return value


def format_taipei(value: datetime | None) -> str:
    """YYYY-MM-DD HH:mm:ss in Asia/Taipei. Naive values are UTC."""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def content_disposition(name: str, now: datetime | None = None) -> str:
    moment = now or datetime.now(TAIPEI)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TAIPEI)
    else:
        moment = moment.astimezone(TAIPEI)
    filename = f"{name}_{moment.strftime('%Y%m%d-%H%M')}.csv"
    return f"attachment; filename*=UTF-8''{quote(filename, safe='')}"


def _write_rows(rows: Iterable[Sequence[object]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    for row in rows:
        writer.writerow([sanitize_cell(cell) for cell in row])
    return buffer.getvalue()


def iter_csv(header: Sequence[str], rows: Iterable[Sequence[object]], batch_size: int = 200) -> Iterator[str]:
    """Yield the header (with BOM) first, then row batches, so callers need not hold every line."""
    yield BOM + _write_rows([header])
    batch: list[Sequence[object]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= batch_size:
            yield _write_rows(batch)
            batch = []
    if batch:
        yield _write_rows(batch)


def csv_response(chunks: Iterable[str], download_name: str) -> StreamingResponse:
    return StreamingResponse(
        chunks,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": content_disposition(download_name),
            "Cache-Control": "no-store",
        },
    )
