"""The Investments page's report (investment returns design §4.5, §4.8): each holding in an
account in reports with its quantity, average cost, value, gain since bought and the range's
gain and fees, and every sale in the range, valued in the report currency.

The pools (cost_pools) are replayed from the ledger's first day to the range's end, so a
holding's cost does not depend on where the range starts; only the sales booked in the
range are listed. A hybrid account's snapshots are replayed on their days as drift
(holding_events), so each pool ends at the holding's quantity. The range's gain and fees are
holding_gains' over the range as one period, the numbers the Income page counts.

An account in snapshots mode has no gain and no cost, and is not listed. A money holding is
listed with its fx gain only. A holding is listed while it holds something at the end or has
a gain, fees or a missing value in the range.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from lararium.modules.finance.cost_pools import Pool, Sale, replay
from lararium.modules.finance.gain_reports import holding_gains
from lararium.modules.finance.gains import Category
from lararium.modules.finance.holding_events import HoldingKey, Txn, load_events
from lararium.modules.finance.instruments import InstrumentKind
from lararium.modules.finance.report_currency import ReportCurrency, report_currency
from lararium.modules.finance.report_scale import REPORT_PLACES
from lararium.modules.finance.valuation import (
    HoldingStatus,
    holdings_asof,
    require_series_range,
)

GroupBy = Literal["account", "kind"]

_UNIT = Decimal(1).scaleb(-REPORT_PLACES)
_PRECISION = 100
_ZERO = Decimal(0)
_EMPTY = Pool(_ZERO, _ZERO, _ZERO)


@dataclass(frozen=True)
class InvestmentHolding:
    account_id: UUID
    account_name: str
    instrument_id: UUID
    symbol: str
    kind: InstrumentKind
    quantity: Decimal  # at the end of the range
    cost: Decimal | None  # of the known part; None when wholly unknown, and for money
    unknown_quantity: Decimal  # the part of unknown cost
    value: Decimal | None  # None without a price or a rate, and for money
    # The known part's value less its cost; None when the cost or value is unknown.
    gain_since_bought: Decimal | None
    gain_since_bought_pct: Decimal | None  # of the cost; None when it is unknown or 0
    range_gain: Decimal | None  # fees taken off; None without a price or rate in the range
    range_fees: Decimal  # the trade fees charged to it in the range, positive
    category: Category  # fx for money
    status: HoldingStatus  # of its value at the end


@dataclass(frozen=True)
class InvestmentSale:
    transaction_id: UUID
    booking_date: date
    account_id: UUID
    account_name: str
    instrument_id: UUID
    symbol: str
    quantity: Decimal  # positive
    proceeds: Decimal | None  # None without a price or rate
    cost: Decimal | None  # of the known share; None when wholly unknown
    realised: Decimal | None  # of the known share; None when it cannot be told
    fees: Decimal  # positive
    unknown_share: Decimal  # 0..1, the part sold from quantity of unknown cost


@dataclass(frozen=True)
class InvestmentTotals:
    """The holdings' figures added up. Value is all of it; cost, known value and since
    bought are the part of known cost only, so known value less cost is since bought, and
    unknown_cost_count says how many members hold some quantity of unknown cost. A holding
    without a value at the end is in none of the value figures, cost or since bought, nor one
    without a gain in the range in the range's gain (both are in missing_count)."""

    value: Decimal  # every member's value
    cost: Decimal  # of the known part
    known_value: Decimal  # the value of the known part
    gain_since_bought: Decimal  # known value less cost
    unknown_cost_count: int  # members with some quantity of unknown cost
    range_gain: Decimal
    range_fees: Decimal


@dataclass(frozen=True)
class InvestmentGroup(InvestmentTotals):
    key: str  # the account's id, or the instrument kind
    name: str  # the account's name, or the instrument kind


@dataclass(frozen=True)
class InvestmentsReport:
    start: date
    end: date
    currency: str  # the report currency's code
    group_by: GroupBy
    holdings: list[InvestmentHolding]  # by group, then securities before money
    sales: list[InvestmentSale]  # booked in the range, newest first
    groups: list[InvestmentGroup]  # by name
    total: InvestmentTotals
    missing_count: int  # holdings listed without a value at the end or a gain in the range


@dataclass(frozen=True)
class _Info:
    account_name: str
    balance_mode: str
    symbol: str
    kind: InstrumentKind


# The ledger's first day: of a transaction, or of a snapshot (a hybrid account's drift).
_FIRST_DAY = text(
    """
    select least(
      (select min(booking_date) from finance.transactions where status <> 'void'),
      (select min(as_of_date) from finance.balance_snapshots)
    )
"""
)

_INFO = text(
    """
    select h.account_id, a.name as account_name, a.balance_mode::text as balance_mode,
      h.instrument_id, i.symbol, i.kind::text as kind
    from unnest(:accounts, :instruments) as h(account_id, instrument_id)
    join finance.accounts a on a.id = h.account_id
    join finance.instruments i on i.id = h.instrument_id
"""
).bindparams(
    bindparam("accounts", type_=ARRAY(PG_UUID(as_uuid=True))),
    bindparam("instruments", type_=ARRAY(PG_UUID(as_uuid=True))),
)


def _round(amount: Decimal) -> Decimal:
    return amount.quantize(_UNIT, rounding=ROUND_HALF_UP)


async def _infos(session: AsyncSession, keys: Collection[HoldingKey]) -> dict[HoldingKey, _Info]:
    if not keys:
        return {}
    rows = await session.execute(
        _INFO,
        {
            "accounts": [key.account_id for key in keys],
            "instruments": [key.instrument_id for key in keys],
        },
    )
    return {
        HoldingKey(r.account_id, r.instrument_id): _Info(
            r.account_name, r.balance_mode, r.symbol, cast(InstrumentKind, r.kind)
        )
        for r in rows
    }


def _until(txns: Iterable[Txn], end: date) -> list[Txn]:
    """The transactions as they stand at the end of `end`: an IBKR corporate action whose
    rows run past it keeps only the rows booked by then. A snapshot keeps its legs past it,
    which replay does not replay but splits the snapshot's day by."""
    kept: list[Txn] = []
    for txn in txns:
        legs = tuple(leg for leg in txn.legs if leg.day <= end or leg.drift)
        if len(legs) == len(txn.legs):
            kept.append(txn)
        elif legs:
            kept.append(replace(txn, legs=legs))
    return kept


async def investments_report(
    session: AsyncSession,
    start: date,
    end: date,
    excluded: Collection[UUID] = (),
    *,
    currency: ReportCurrency | None = None,
    group_by: GroupBy = "account",
) -> InvestmentsReport:
    """The holdings of the accounts in reports (not `excluded`) at the end of `end`, with
    the range's gains and the sales booked start to end, both included, in the currency (by
    default the setting)."""
    require_series_range(start, end)
    currency = currency or await report_currency(session, None)
    first: date | None = await session.scalar(_FIRST_DAY)
    first = min(first or end, end)
    events = await load_events(session, first, end, [], excluded, currency_id=currency.id)
    pools, sales = replay(_until(events.txns, end), currency.id, end)
    gains = await holding_gains(session, start, end, None, excluded, currency_id=currency.id)
    at_end = {
        HoldingKey(row.account_id, row.instrument_id): row
        for row in await holdings_asof(session, end, excluded, currency_id=currency.id)
    }
    range_gains = {gain.key: gain for gain in gains.gains}  # one period: one gain per holding
    left_out = {key for key, _ in gains.missing}
    shown = set(at_end) | set(range_gains) | left_out
    infos = await _infos(session, shown | set(pools) | {sale.key for sale in sales})

    holdings: list[InvestmentHolding] = []
    with localcontext(prec=_PRECISION):
        for key in shown:
            info = infos[key]
            if info.balance_mode == "snapshots":
                continue
            row = at_end.get(key)
            quantity = row.quantity if row else _ZERO
            gain = range_gains.get(key)
            range_gain = None if key in left_out else (gain.amount if gain else _ZERO)
            fees = gains.fees.get(key, _ZERO)  # a holding left out has its fees too
            if not quantity and not range_gain and not fees and key not in left_out:
                continue
            value = _ZERO if row is None else None if row.value is None else _round(row.value)
            figures = _Figures(quantity, range_gain, fees, row.status if row else "ok")
            holdings.append(
                _holding(key, info, figures, value, pools.get(key, _EMPTY))
                if info.kind != "fiat"
                else _money(key, info, figures)
            )

    def group_of(h: InvestmentHolding) -> tuple[str, str]:
        return (str(h.account_id), h.account_name) if group_by == "account" else (h.kind, h.kind)

    holdings.sort(
        key=lambda h: (
            group_of(h)[1],
            group_of(h)[0],
            h.category == "fx",
            h.account_name,
            h.symbol,
            str(h.account_id),
            str(h.instrument_id),
        )
    )
    grouped: dict[tuple[str, str], list[InvestmentHolding]] = defaultdict(list)
    for h in holdings:
        grouped[group_of(h)].append(h)
    groups = [
        InvestmentGroup(key=key, name=name, **vars(_totals(members)))
        for (key, name), members in sorted(grouped.items(), key=lambda g: (g[0][1], g[0][0]))
    ]

    listed = [_sale(sale, infos[sale.key]) for sale in sales if start <= sale.booking_date <= end]
    # Newest first; two sorts, because the date reverses and the rest does not.
    listed.sort(key=lambda s: (str(s.transaction_id), str(s.account_id), str(s.instrument_id)))
    listed.sort(key=lambda s: s.booking_date, reverse=True)

    return InvestmentsReport(
        start=start,
        end=end,
        currency=currency.code,
        group_by=group_by,
        holdings=holdings,
        sales=listed,
        groups=groups,
        total=_totals(holdings),
        missing_count=sum(1 for h in holdings if h.status != "ok" or h.range_gain is None),
    )


@dataclass(frozen=True)
class _Figures:  # what every holding gives, money or not
    quantity: Decimal
    range_gain: Decimal | None
    range_fees: Decimal
    status: HoldingStatus


def _holding(
    key: HoldingKey, info: _Info, figures: _Figures, value: Decimal | None, pool: Pool
) -> InvestmentHolding:
    """A security holding: its cost from its pool, and since bought for the part of known
    cost, as a percentage of that cost (of its size, for a short's negative cost)."""
    unknown = pool.unknown_quantity
    cost = None if unknown and unknown == pool.quantity else pool.cost
    since: Decimal | None = None
    if cost is not None and value is not None:
        known = value if not unknown else _round(value * (1 - unknown / pool.quantity))
        since = known - cost
    return InvestmentHolding(
        account_id=key.account_id,
        account_name=info.account_name,
        instrument_id=key.instrument_id,
        symbol=info.symbol,
        kind=info.kind,
        quantity=figures.quantity,
        cost=cost,
        unknown_quantity=unknown,
        value=value,
        gain_since_bought=since,
        gain_since_bought_pct=None
        if since is None or not cost
        else _round(since / abs(cost) * 100),
        range_gain=figures.range_gain,
        range_fees=figures.range_fees,
        category="investment",
        status=figures.status,
    )


def _money(key: HoldingKey, info: _Info, figures: _Figures) -> InvestmentHolding:
    """A money holding: its quantity and fx gain only."""
    return InvestmentHolding(
        account_id=key.account_id,
        account_name=info.account_name,
        instrument_id=key.instrument_id,
        symbol=info.symbol,
        kind=info.kind,
        quantity=figures.quantity,
        cost=None,
        unknown_quantity=_ZERO,
        value=None,
        gain_since_bought=None,
        gain_since_bought_pct=None,
        range_gain=figures.range_gain,
        range_fees=figures.range_fees,
        category="fx",
        status=figures.status,
    )


def _sale(sale: Sale, info: _Info) -> InvestmentSale:
    """A sale as cost_pools gives it; one wholly of unknown cost has no cost or realised."""
    unknown = sale.unknown_share == 1
    return InvestmentSale(
        transaction_id=sale.transaction_id,
        booking_date=sale.booking_date,
        account_id=sale.key.account_id,
        account_name=info.account_name,
        instrument_id=sale.key.instrument_id,
        symbol=info.symbol,
        quantity=sale.quantity,
        proceeds=sale.proceeds,
        cost=None if unknown else sale.cost,
        realised=None if unknown else sale.realised,
        fees=sale.fees,
        unknown_share=sale.unknown_share,
    )


def _totals(holdings: Iterable[InvestmentHolding]) -> InvestmentTotals:
    """The members' figures added up: a holding's known part is in cost and since bought
    when it has a value (since bought is then given), and its known part's value is its cost
    plus its since bought."""
    value = cost = since = gain = fees = _ZERO
    unknown = 0
    for h in holdings:
        value += h.value or _ZERO
        if h.gain_since_bought is not None:
            cost += h.cost or _ZERO
            since += h.gain_since_bought
        if h.unknown_quantity:
            unknown += 1
        gain += h.range_gain or _ZERO
        fees += h.range_fees
    return InvestmentTotals(
        value=value,
        cost=cost,
        known_value=cost + since,
        gain_since_bought=since,
        unknown_cost_count=unknown,
        range_gain=gain,
        range_fees=fees,
    )
