"""The Income page's report: what came in over a range, by period, category and entry.

It reads the same flows as the cash-flow report (`cashflow.flows`), keeps the positive ones
that are not refunds (a refund is negative spending there, never income), money moved in from
a hidden account among them, and groups them, so its total is the cash-flow report's income.
An entry is the positive flows of one transaction and instrument added up, in the source's
instrument (a reward of 0.00012 BTC is one entry) beside its value in the
report currency. An entry without a price or an FX rate is listed with no amount and left
out of every total, as the cash-flow report leaves out such a flow (income-categories design
§4.5).

Unlike the cash-flow report (and so the Overview's income card), this one does not share an
amount between its transaction's category splits: an entry has one effective category, and
the category totals are its entries added up, so they always agree with the entries listed.
A split income (a Monzo one the owner has not categorised) is therefore counted under its
category here and shared between its splits there, and the per-category numbers of the two
can differ while their totals agree.

The holdings' gains are income too (investment returns design §4.4), in the totals, periods
and categories ("investment", "fx") as in the cash-flow report. They are listed apart from
the entries, one per holding over the range: a gain has no transaction, so no transaction id
for the category picker and no owner's category.
"""

from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from lararium.modules.finance.cashflow import (
    Bucket,
    Flow,
    flows,
    not_spending,
    period_start,
    periods_of,
)
from lararium.modules.finance.gain_reports import holding_gains, holdings_left_out
from lararium.modules.finance.gains import Category, HoldingGain, Reconciliation
from lararium.modules.finance.holding_events import HoldingKey
from lararium.modules.finance.owner_categories import UNCATEGORISED, known_owner_categories
from lararium.modules.finance.report_currency import ReportCurrency, report_currency


@dataclass(frozen=True)
class IncomeCategory:
    category: str | None  # None: neither the owner nor the source gave one
    amount: Decimal


@dataclass(frozen=True)
class IncomePeriod:
    start: date  # the period's first day; a week starts on Monday
    total: Decimal
    by_category: list[IncomeCategory]


@dataclass(frozen=True)
class IncomeEntry:
    transaction_id: UUID
    booking_date: date
    account_id: UUID | None
    account_name: str | None
    description: str
    counterparty_name: str | None
    quantity: Decimal  # in the instrument the source gave
    instrument: str  # its code: a currency or an asset's symbol
    amount: Decimal | None  # in the report currency; None without a price or FX rate
    source_category: str | None
    income_kind: str | None
    owner_category: str | None
    category: str | None  # the effective category
    hidden_account_name: str | None  # a move from a hidden account: that account's name


@dataclass(frozen=True)
class IncomeGain:
    """One holding's gain over the range (investment returns design §4.4): no transaction,
    so no transaction id and no owner's category."""

    account_id: UUID
    account_name: str
    instrument_id: UUID
    instrument: str  # its code: a currency or an asset's symbol
    category: Category  # investment, or fx for money
    amount: Decimal  # in the report currency, the fees already taken off
    fees: Decimal  # the trade fees charged to it, positive


@dataclass(frozen=True)
class IncomeReport:
    start: date
    end: date
    bucket: Bucket
    currency: str  # the report currency's code
    total: Decimal  # the gains included
    # Entries, and holdings in any period, left out of the totals for lack of a price or an
    # FX rate.
    missing_count: int
    periods: list[IncomePeriod]  # every period of the range, in order
    categories: list[IncomeCategory]  # largest first, then by name; none last
    entries: list[IncomeEntry]  # newest first, then by transaction id
    known_categories: list[str]  # every owner category in use, for the picker
    gains: list[IncomeGain]  # non-zero, largest first by absolute amount
    # Every trade fee charged in the range (of the account, with `account_id`), positive:
    # a holding's left out of the gains for want of a value too. Not narrowed by category.
    fees: Decimal
    # The cash-flow report's, of every account in reports whatever `account_id` is.
    reconciliation: Reconciliation


def _entries(positive: list[Flow]) -> list[IncomeEntry]:
    """One entry per transaction and instrument: the flows' quantities and amounts added."""
    groups: dict[tuple[UUID, UUID], list[Flow]] = defaultdict(list)
    for flow in positive:
        groups[flow.transaction_id, flow.instrument_id].append(flow)
    entries: list[IncomeEntry] = []
    for parts in groups.values():
        first = parts[0]
        # One part without a value leaves the whole entry without one: a partial sum would
        # read as the entry's worth.
        amount: Decimal | None = Decimal(0)
        for part in parts:
            amount = None if amount is None or part.amount is None else amount + part.amount
        entries.append(
            IncomeEntry(
                transaction_id=first.transaction_id,
                booking_date=first.day,
                account_id=first.account_id,
                account_name=first.account_name,
                description=first.description,
                counterparty_name=first.counterparty_name,
                quantity=sum((part.quantity for part in parts), Decimal(0)),
                instrument=first.instrument_code,
                amount=amount,
                source_category=first.source_category,
                income_kind=first.income_kind,
                owner_category=first.owner_category,
                category=first.category,
                hidden_account_name=next(
                    (part.hidden_account_name for part in parts if part.hidden_account_name), None
                ),
            )
        )
    # Newest first; two sorts, because the date reverses and the id does not.
    entries.sort(key=lambda e: e.transaction_id)
    entries.sort(key=lambda e: e.booking_date, reverse=True)
    return entries


# Each holding's account name and instrument code.
_NAMES = text(
    """
    select h.account_id, a.name as account_name, h.instrument_id, i.symbol
    from unnest(:accounts, :instruments) as h(account_id, instrument_id)
    join finance.accounts a on a.id = h.account_id
    join finance.instruments i on i.id = h.instrument_id
"""
).bindparams(
    bindparam("accounts", type_=ARRAY(PG_UUID(as_uuid=True))),
    bindparam("instruments", type_=ARRAY(PG_UUID(as_uuid=True))),
)


async def _gains(session: AsyncSession, gains: Sequence[HoldingGain]) -> list[IncomeGain]:
    """One row per holding over the range: its periods' gains added up, non-zero ones only."""
    amounts: dict[HoldingKey, Decimal] = defaultdict(Decimal)
    fees: dict[HoldingKey, Decimal] = defaultdict(Decimal)
    categories: dict[HoldingKey, Category] = {}
    for gain in gains:
        amounts[gain.key] += gain.amount
        fees[gain.key] += gain.fees
        categories[gain.key] = gain.category
    keys = [key for key in amounts if amounts[key] or fees[key]]
    if not keys:
        return []
    rows = await session.execute(
        _NAMES,
        {
            "accounts": [key.account_id for key in keys],
            "instruments": [key.instrument_id for key in keys],
        },
    )
    names = {HoldingKey(r.account_id, r.instrument_id): (r.account_name, r.symbol) for r in rows}
    listed = [
        IncomeGain(
            account_id=key.account_id,
            account_name=names[key][0],
            instrument_id=key.instrument_id,
            instrument=names[key][1],
            category=categories[key],
            amount=amounts[key],
            fees=fees[key],
        )
        for key in keys
    ]
    listed.sort(key=lambda g: (-abs(g.amount), g.account_name, g.instrument, g.account_id))
    return listed


def by_amount(totals: dict[str | None, Decimal]) -> list[tuple[str | None, Decimal]]:
    """Category totals, largest first, then by name; no category last. The Spending page's
    order too."""
    return sorted(totals.items(), key=lambda item: (-item[1], item[0] is None, item[0] or ""))


def _by_amount(totals: dict[str | None, Decimal]) -> list[IncomeCategory]:
    return [IncomeCategory(category, amount) for category, amount in by_amount(totals)]


async def income_report(
    session: AsyncSession,
    start: date,
    end: date,
    bucket: Bucket = "month",
    excluded: Collection[UUID] = (),
    account_id: UUID | None = None,
    category: str | None = None,
    *,
    currency: ReportCurrency | None = None,
) -> IncomeReport:
    """What came in from start to end, both included.

    `account_id` narrows everything to one account's entries and gains, but the
    reconciliation. `category` narrows the listed entries and gains only, never the totals:
    "uncategorised" picks those with no category, "investment" and "fx" the gains. Amounts
    are in the currency, by default the setting.
    """
    currency = currency or await report_currency(session, None)
    every = await flows(session, start, end, excluded, currency_id=currency.id)
    positive = [f for f in every if f.quantity > 0 and not f.refund]
    if account_id is not None:
        positive = [f for f in positive if f.account_id == account_id]
    entries = _entries(positive)

    by_period: dict[date, Decimal] = defaultdict(Decimal)
    by_period_category: dict[date, dict[str | None, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    by_category: dict[str | None, Decimal] = defaultdict(Decimal)
    missing_count = 0
    for entry in entries:
        if entry.amount is None:
            missing_count += 1
            continue
        period = period_start(entry.booking_date, bucket)
        by_period[period] += entry.amount
        by_period_category[period][entry.category] += entry.amount
        by_category[entry.category] += entry.amount

    gains = await holding_gains(session, start, end, bucket, excluded, currency_id=currency.id)
    shown_gains = [g for g in gains.gains if account_id is None or g.key.account_id == account_id]
    for gain in shown_gains:
        period = period_start(gain.period, bucket)
        by_period[period] += gain.amount
        by_period_category[period][gain.category] += gain.amount
        by_category[gain.category] += gain.amount
    missing_count += holdings_left_out(gains, account_id)
    listed_gains = await _gains(session, shown_gains)

    if category is not None:
        wanted = None if category == UNCATEGORISED else category
        shown = [e for e in entries if e.category == wanted]
        listed_gains = [g for g in listed_gains if g.category == wanted]
    else:
        shown = entries

    return IncomeReport(
        start=start,
        end=end,
        bucket=bucket,
        currency=currency.code,
        total=sum(by_period.values(), Decimal(0)),
        missing_count=missing_count,
        periods=[
            IncomePeriod(period, by_period[period], _by_amount(by_period_category[period]))
            for period in periods_of(start, end, bucket)
        ],
        categories=_by_amount(by_category),
        entries=shown,
        known_categories=await known_owner_categories(session, "income", excluded),
        gains=listed_gains,
        fees=sum(
            (
                fee
                for key, fee in gains.fees.items()
                if account_id is None or key.account_id == account_id
            ),
            Decimal(0),
        ),
        reconciliation=replace(gains.reconciliation, not_spending=not_spending(every)),
    )
