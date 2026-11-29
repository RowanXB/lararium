"""Thin wrappers over the versioned valuation functions in the database (migrations 0006, 0051).

The SQL functions are the shared contract; BI and MCP call the same ones directly.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import Date, Row, TextClause, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from lararium.modules.finance.errors import FinanceValidationError
from lararium.modules.finance.report_currency import report_currency
from lararium.modules.finance.system_accounts import system_account_ids

HoldingStatus = Literal["ok", "missing_price", "missing_fx"]


@dataclass(frozen=True)
class BalanceRow:
    account_id: UUID
    instrument_id: UUID
    quantity: Decimal
    snapshot_quantity: Decimal | None
    snapshot_date: date | None


@dataclass(frozen=True)
class HoldingRow:
    account_id: UUID
    account_name: str
    instrument_id: UUID
    symbol: str
    quantity: Decimal
    unit_price: Decimal | None
    price_currency_id: UUID | None
    fx_rate: Decimal | None
    value: Decimal | None  # in the report currency; None unless status is "ok"
    status: HoldingStatus
    balance_mode: str  # the account's
    snapshot_date: date | None  # of the snapshot the quantity starts from, if any


@dataclass(frozen=True)
class NetWorthPoint:
    day: date
    value: Decimal
    missing_count: int  # holdings left out of value for lack of a price or FX rate


async def balances_asof(session: AsyncSession, day: date) -> list[BalanceRow]:
    rows = await session.execute(
        text("select * from finance.v1_balances_asof(:day) order by account_id, instrument_id"),
        {"day": day},
    )
    return [
        BalanceRow(
            account_id=row.account_id,
            instrument_id=row.instrument_id,
            quantity=row.quantity,
            snapshot_quantity=row.snapshot_quantity,
            snapshot_date=row.snapshot_date,
        )
        for row in rows
    ]


# What one unit of the instrument `{instrument}` (an alias of a finance.instruments row) is
# worth on the day `{day}` (an expression) in the currency bound as `:currency`, as
# v2_valuation_asof values a holding: money at the day's FX rate, another asset at its latest
# price on or before the day, converted at the day's rate. NULL without a price or a rate. A
# lateral subquery giving `unit_value`: `left join lateral <it> uv on true`.
UNIT_VALUE_LATERAL = """(
      select uv_price.unit_price
          * finance.v1_fx_rate(uv_price.price_currency_id, :currency, {day}) as unit_value
      from (
        select 1::numeric as unit_price, {instrument}.id as price_currency_id
        where {instrument}.kind = 'fiat'
        union all
        (select uv_pc.price, uv_pc.quote_instrument_id
         from finance.prices uv_pc
         where {instrument}.kind <> 'fiat' and uv_pc.instrument_id = {instrument}.id
           and uv_pc.as_of_date <= {day}
         order by uv_pc.as_of_date desc, (uv_pc.source = 'manual') desc,
           uv_pc.recorded_at desc
         limit 1)
      ) uv_price
    )"""


# The transaction `t` is a side of a transfer to or from an excluded account (bound as
# `:excluded`): its out, in, placeholder or settlement transaction. What it posts on In
# transit is left out of In transit's balance; holding_events puts it on the hidden side.
HIDDEN_TRANSFER_SQL = """exists (
          select 1 from finance.transfers tr
          where t.id in (tr.out_transaction_id, tr.in_transaction_id,
                         tr.placeholder_transaction_id, tr.settlement_transaction_id)
            and (tr.from_account_id = any(:excluded) or tr.to_account_id = any(:excluded))
        )"""


# v2_valuation_asof without the excluded accounts' holdings, and without what In transit
# holds for a transfer to or from one of them: In transit is shared by every transfer, so
# leaving out the account alone would keep the money on its way to or from it. In transit
# is a transactions-mode asset, so its balance is its postings to the day, valued as
# v2_valuation_asof values a holding. `{day}` is the day's expression; `:currency` the
# currency to value in. With nothing excluded it is v2_valuation_asof.
_SHOWN_HOLDINGS = (
    """
    select v.account_id, v.account_name, v.instrument_id, v.symbol, v.quantity, v.unit_price,
      v.price_currency_id, v.fx_rate, v.value, v.status, v.balance_mode, v.snapshot_date
    from finance.v2_valuation_asof({day}, :currency) v
    where v.account_id <> all(:excluded) and v.account_id is distinct from :in_transit
    union all
    select a.id, a.name, b.instrument_id, i.symbol, b.quantity, pr.unit_price,
      pr.price_currency_id, fx.rate,
      case when pr.unit_price is not null and fx.rate is not null
        then b.quantity * pr.unit_price * fx.rate end,
      case
        when pr.unit_price is null then 'missing_price'
        when fx.rate is null then 'missing_fx'
        else 'ok'
      end,
      a.balance_mode::text, null::date
    from (
      select p.instrument_id, sum(p.quantity) as quantity
      from finance.postings p
      join finance.transactions t on t.id = p.transaction_id
      where p.account_id = :in_transit and t.status <> 'void' and t.booking_date <= {day}
        and not """
    + HIDDEN_TRANSFER_SQL
    + """
      group by p.instrument_id
    ) b
    join finance.accounts a on a.id = :in_transit
    join finance.instruments i on i.id = b.instrument_id
    left join lateral (
      select 1::numeric as unit_price, i.id as price_currency_id
      where i.kind = 'fiat'
      union all
      (select pc.price, pc.quote_instrument_id
       from finance.prices pc
       where i.kind <> 'fiat' and pc.instrument_id = i.id and pc.as_of_date <= {day}
       order by pc.as_of_date desc, (pc.source = 'manual') desc, pc.recorded_at desc
       limit 1)
    ) pr on true
    cross join lateral (
      select finance.v1_fx_rate(pr.price_currency_id, :currency, {day}) as rate
    ) fx
    where not i.hidden and b.quantity <> 0
"""
)

_HOLDING_ORDER = "account_name, symbol, account_id, instrument_id"


def _shown(sql: str) -> TextClause:
    return text(sql).bindparams(
        bindparam("excluded", type_=ARRAY(PG_UUID(as_uuid=True))),
        bindparam("in_transit", type_=PG_UUID(as_uuid=True)),
        bindparam("currency", type_=PG_UUID(as_uuid=True)),
    )


async def _shown_params(
    session: AsyncSession, excluded: Collection[UUID], currency_id: UUID | None
) -> dict[str, object]:
    """The binds of _SHOWN_HOLDINGS; no currency means the setting."""
    if currency_id is None:
        currency_id = (await report_currency(session, None)).id
    return {
        "excluded": list(excluded),
        "in_transit": (await system_account_ids(session)).get("in_transit"),
        "currency": currency_id,
    }


def _holding(row: Row[Any]) -> HoldingRow:
    return HoldingRow(
        account_id=row.account_id,
        account_name=row.account_name,
        instrument_id=row.instrument_id,
        symbol=row.symbol,
        quantity=row.quantity,
        unit_price=row.unit_price,
        price_currency_id=row.price_currency_id,
        fx_rate=row.fx_rate,
        value=row.value,
        status=cast(HoldingStatus, row.status),
        balance_mode=row.balance_mode,
        snapshot_date=row.snapshot_date,
    )


async def holdings_asof(
    session: AsyncSession,
    day: date,
    excluded: Collection[UUID] = (),
    *,
    currency_id: UUID | None = None,
) -> list[HoldingRow]:
    """Holdings on the day valued in the currency (by default the setting), without those of
    the `excluded` accounts or what In transit holds for a transfer to or from one of them."""
    rows = await session.execute(
        _shown(
            "select * from ("
            + _SHOWN_HOLDINGS.format(day="cast(:day as date)")
            + f") h order by {_HOLDING_ORDER}"
        ),
        {"day": day} | await _shown_params(session, excluded, currency_id),
    )
    return [_holding(row) for row in rows]


async def holdings_on_days(
    session: AsyncSession,
    days: Sequence[date],
    excluded: Collection[UUID],
    *,
    currency_id: UUID | None = None,
) -> dict[date, list[HoldingRow]]:
    """holdings_asof for each of the days, in one query; every day is a key."""
    rows = await session.execute(
        _shown(
            "select d.day as holding_day, h.*"
            " from unnest(:days) as d(day) cross join lateral ("
            + _SHOWN_HOLDINGS.format(day="d.day")
            + f") h order by d.day, {_HOLDING_ORDER}"
        ).bindparams(bindparam("days", type_=ARRAY(Date))),
        {"days": sorted(set(days))} | await _shown_params(session, excluded, currency_id),
    )
    holdings: dict[date, list[HoldingRow]] = {day: [] for day in days}
    for row in rows:
        holdings[row.holding_day].append(_holding(row))
    return holdings


# Each day of a series is a full valuation, so this bounds the work one call can start.
MAX_SERIES_DAYS = 3653  # ten years


def require_series_range(start: date, end: date) -> None:
    if end < start:
        raise FinanceValidationError("the series must not end before it starts")
    if (end - start).days + 1 > MAX_SERIES_DAYS:
        raise FinanceValidationError(f"a series covers at most {MAX_SERIES_DAYS} days")


# v2_net_worth_series over _SHOWN_HOLDINGS.
_NET_WORTH = (
    """
    select d.day,
      coalesce(sum(v.value) filter (where v.status = 'ok'), 0) as value,
      (count(*) filter (where v.status <> 'ok'))::int as missing_count
    from (select :start + n as day from generate_series(0, :end - :start) as n) d
    left join lateral (
"""
    + _SHOWN_HOLDINGS.format(day="d.day")
    + """
    ) v on true
    group by d.day
    order by d.day
"""
)


async def net_worth_series(
    session: AsyncSession,
    start: date,
    end: date,
    excluded: Collection[UUID] = (),
    *,
    currency_id: UUID | None = None,
    opening: bool = False,
) -> list[NetWorthPoint]:
    """Net worth for every day from start to end, both included, valuing the holdings
    holdings_asof would give for `excluded` and the currency. With `opening`, the close of
    the day before start comes first, read in the same statement so a change from it is of
    one ledger; the bound is the range's own."""
    require_series_range(start, end)
    if opening:
        if start == date.min:
            raise FinanceValidationError("a series from the first day has no day before it")
        start -= timedelta(days=1)
    rows = await session.execute(
        _shown(_NET_WORTH).bindparams(bindparam("start", type_=Date), bindparam("end", type_=Date)),
        {"start": start, "end": end} | await _shown_params(session, excluded, currency_id),
    )
    return [
        NetWorthPoint(day=row.day, value=row.value, missing_count=row.missing_count) for row in rows
    ]
