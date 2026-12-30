"""沪深日间交易日安排；仅使用决策日已发布的交易所公告，不依赖行情行。

cn_exchange_notices.csv 的年度行确认全年覆盖；补充公告单独新增行，不能覆写
年度原始计划。公告只记录发布日期，在次一自然日起使用，避免假定收盘前已发布。
此处是交易时段的日历，不是个别标的的可交易性或期货夜盘日历。
"""
from __future__ import annotations

import csv
from datetime import date, timedelta
from functools import cache
from pathlib import Path


_DAY = timedelta(days=1)
_NOTICES = Path(__file__).with_name("cn_exchange_notices.csv")


@cache
def _notices() -> tuple[dict[int, date], dict[date, date]]:
    annual: dict[int, date] = {}
    closed: dict[date, date] = {}
    with _NOTICES.open(encoding="utf-8", newline="") as notice_file:
        for row in csv.DictReader(notice_file):
            published = date.fromisoformat(row["published_on"])
            if row["coverage_year"]:
                year = int(row["coverage_year"])
                if year in annual or published >= date(year, 1, 1):
                    raise ValueError(f"Invalid annual exchange calendar notice for {year}")
                annual[year] = published
            ranges = row["closure_dates_inclusive"].split()
            if not ranges or not row["source"]:
                raise ValueError(f"Incomplete exchange calendar notice: {published}")
            for interval in ranges:
                days = interval.split("/")
                start, end = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
                if len(days) > 2 or start > end:
                    raise ValueError(f"Invalid exchange closure range: {interval}")
                while start <= end:
                    closed[start] = min(published, closed.get(start, published))
                    start += _DAY
    return annual, closed


class CalendarUnavailableError(ValueError):
    """Requested year's exchange schedule is missing or not yet published."""


def is_scheduled_session(day: date, *, as_of: date) -> bool:
    """Return the published schedule as known at the decision, not realised future dates."""
    annual, closed = _notices()
    published = annual.get(day.year)
    if published is None or published >= as_of:
        raise CalendarUnavailableError(
            f"No published CN exchange calendar for {day.year} as of {as_of}; "
            "update cn_exchange_notices.csv from an exchange notice. No weekday/quote fallback."
        )
    notice = closed.get(day)
    return day.weekday() < 5 and (notice is None or notice >= as_of)


def next_scheduled_session(day: date, *, as_of: date) -> date:
    candidate = day + _DAY
    while not is_scheduled_session(candidate, as_of=as_of):
        candidate += _DAY
    return candidate


def month_complete_after_close(day: date) -> bool:
    """Even when next year's notice is not available, December can be complete."""
    is_scheduled_session(day, as_of=day)  # verify coverage even on the last civil day
    candidate = day + _DAY
    while candidate.month == day.month:
        if is_scheduled_session(candidate, as_of=day):
            return False
        candidate += _DAY
    return True


def is_month_end_session(day: date) -> bool:
    return is_scheduled_session(day, as_of=day) and month_complete_after_close(day)
