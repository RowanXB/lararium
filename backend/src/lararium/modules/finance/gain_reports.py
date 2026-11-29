"""The holdings' gains over a report's range and buckets (investment returns design §4.2,
§4.4): the events holding_events loads, through the pure engine in gains.

Its own module, so gains stays pure and the cash-flow and income reports, which add the
gains to their income, can import it.
"""

from collections.abc import Collection
from datetime import date, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from lararium.modules.finance.errors import FinanceValidationError
from lararium.modules.finance.gains import Gains, compute_gains
from lararium.modules.finance.holding_events import load_events
from lararium.modules.finance.report_periods import Bucket, periods_of
from lararium.modules.finance.valuation import require_series_range

# A day bucket values every holding at the end of every day of the range, one valuation per
# day; over years that passes the statement timeout. The pages ask for days up to 45 only.
MAX_DAILY_DAYS = 366


def gain_periods(start: date, end: date, bucket: Bucket | None) -> list[tuple[date, date]]:
    """The range's periods, first and last day, cut to the range: a bucket's first and
    last periods may start before it or end after it. None is one period for the range."""
    if bucket is None:
        return [(start, end)]
    starts = periods_of(start, end, bucket)
    ends = [following - timedelta(days=1) for following in starts[1:]] + [end]
    return [(max(first, start), last) for first, last in zip(starts, ends, strict=True)]


async def holding_gains(
    session: AsyncSession,
    start: date,
    end: date,
    bucket: Bucket | None,
    excluded: Collection[UUID],
    *,
    currency_id: UUID,
) -> Gains:
    """Each holding's gain in each period of the range, start to end both included, valued
    in the currency, and the reconciliation over the range. A gain's `period` is its
    period's first day within the range (`period_start` of it is the report's period). A
    day bucket covers at most MAX_DAILY_DAYS days (FinanceValidationError past that), so
    the cash-flow and income reports, which call this, refuse it too."""
    require_series_range(start, end)
    if start == date.min:  # a gain starts from the close of the day before
        raise FinanceValidationError("a report cannot start on the first representable day")
    if bucket == "day" and (end - start).days + 1 > MAX_DAILY_DAYS:
        raise FinanceValidationError(
            f"a daily breakdown covers at most {MAX_DAILY_DAYS} days; use week or month"
        )
    periods = gain_periods(start, end, bucket)
    boundary_days = sorted(
        {day for first, last in periods for day in (first - timedelta(days=1), last)}
    )
    events = await load_events(
        session, start, end, boundary_days, excluded, currency_id=currency_id
    )
    return compute_gains(events, periods)


def holdings_left_out(gains: Gains, account_id: UUID | None = None) -> int:
    """The holdings (of the account, else of any) left out of a period for lack of a price
    or an FX rate: what a report adds to its missing_count, each once, whatever the bucket,
    as each flow without a value counts once."""
    return len(
        {key for key, _ in gains.missing if account_id is None or key.account_id == account_id}
    )
