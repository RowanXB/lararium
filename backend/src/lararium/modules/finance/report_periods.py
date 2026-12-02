"""The periods a report's range is cut into: days, weeks starting on Monday, or months.

A leaf of the reports (cashflow, gain_reports and the pages' reports import it), so the
gains can be cut as the flows are without importing the cash-flow report.
"""

from datetime import date, timedelta
from typing import Literal

Bucket = Literal["day", "week", "month"]


def period_start(day: date, bucket: Bucket) -> date:
    if bucket == "month":
        return day.replace(day=1)
    if bucket == "week":
        return day - timedelta(days=day.weekday())
    return day


def _next_period(start: date, bucket: Bucket) -> date | None:
    """The first day of the period after the one starting on `start`; None past the last day."""
    try:
        if bucket == "month":
            return date(start.year + start.month // 12, start.month % 12 + 1, 1)
        return start + timedelta(days=7 if bucket == "week" else 1)
    except (OverflowError, ValueError):
        return None


def periods_of(start: date, end: date, bucket: Bucket) -> list[date]:
    periods = [period_start(start, bucket)]
    while (following := _next_period(periods[-1], bucket)) is not None and following <= end:
        periods.append(following)
    return periods
