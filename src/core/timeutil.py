"""時間規則：資料一律存 UTC；營業日固定用台北時區切日。"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Optional, Tuple
from zoneinfo import ZoneInfo

from pydantic import AfterValidator

TAIPEI = ZoneInfo("Asia/Taipei")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """沒有時區的值視為 UTC（SQLite 讀回來就是這樣）；有時區的換成 UTC。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def utc_bound(value: Optional[datetime]) -> Optional[datetime]:
    return None if value is None else as_utc(value)


def taipei_day_start(day: date) -> datetime:
    """台北 day 00:00 換成 UTC。"""
    return datetime.combine(day, time.min, tzinfo=TAIPEI).astimezone(timezone.utc)


def taipei_day_range(start_day: date, end_day: Optional[date] = None) -> Tuple[datetime, datetime]:
    """[start_day 台北 00:00, end_day 隔天台北 00:00)，皆為 UTC。end_day 省略代表同一天。"""
    last = end_day if end_day is not None else start_day
    return taipei_day_start(start_day), taipei_day_start(last + timedelta(days=1))


# 回應裡的時間一律序列化成帶時區的 UTC。
UtcDateTime = Annotated[datetime, AfterValidator(as_utc)]
