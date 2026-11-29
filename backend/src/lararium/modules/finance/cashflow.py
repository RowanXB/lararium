"""Income and spending over a range of days, in a report currency (by default the setting).

Money comes in or goes out where a transaction posts to an account outside the reports: an
income, expense or equity account, which is also where a connector puts the unknown side of
what it reads (Unassigned); an account left out of reports, which counts as someone else's;
or In transit on a side of a transfer to or from such a hidden account. A posting there is
the mirror of what happened to the owner's money, so its negation is the flow: positive is
income, negative is spending, except that a positive flow the source marks as a refund (money
back for an earlier payment) is negative spending, counted in the period it is booked. A
transaction wholly on the hidden side (a hidden account's own payment, its side of a
transfer, the settlement of a transfer to or from it) is no flow. `flow_postings.py` holds
that definition. A transfer between shown accounts posts to In transit, an asset, and a trade
moves value inside one account, so neither is a flow. Opening balances are where an account's
history starts, not income. A trade fee's other side is no flow (the fee is the trade's
cost), nor is the cash of a corporate action (the departing security's proceeds). Money
counts, and an asset other than money only when the source states its transaction is income
of a kind (a coin reward, and its reversal), valued at the asset's price on its booking day:
a security arriving from nowhere (a corporate action, a transfer in kind) or a coin spent on
a fee is neither income nor spending.

Money moved between a hidden account and a shown one is so a flow like any other, income
when it arrives and spending when it leaves, so net worth's change and income less spending
agree. It has a category and a payee, and names the hidden account it crossed; the source's
include_in_spending and refund marks do not apply to it. The cash-flow report also totals
these moves by hidden account (`hidden_accounts`), and the Income and Spending pages list
them (spending-page design §3.5).

A category is whatever text decides it, not one of a fixed list: the owner's category for the
whole transaction; else, for income only, the kind of income the source states; else the
source's own category (income-categories design §4.2). `flows` is the one definition of a
flow, its category and its value, which every report reads.

The cash-flow report also counts the holdings' gains in each period (gain_reports) as
income, under "investment" and "fx", and returns what else explains net worth's change
over the range (investment returns design §4.4, §4.6).
"""

from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import any_, bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from lararium.modules.finance import models
from lararium.modules.finance.flow_postings import (
    FLOW_POSTING_SQL,
    HIDDEN_ACCOUNT_SQL,
    HIDDEN_LEGS_SQL,
    MOVE_SQL,
    flow_bindparams,
    flow_params,
)
from lararium.modules.finance.gain_reports import holding_gains, holdings_left_out
from lararium.modules.finance.gains import Reconciliation
from lararium.modules.finance.owner_categories import OWNER_CATEGORY_SQL
from lararium.modules.finance.report_currency import ReportCurrency, report_currency
from lararium.modules.finance.report_periods import Bucket, period_start, periods_of
from lararium.modules.finance.report_scale import REPORT_PLACES
from lararium.modules.finance.system_accounts import system_account_ids
from lararium.modules.finance.valuation import UNIT_VALUE_LATERAL, require_series_range

TOP_PAYEES = 10


@dataclass(frozen=True)
class PeriodTotal:
    start: date  # the period's first day; a week starts on Monday
    income: Decimal
    spending: Decimal


@dataclass(frozen=True)
class CategoryTotal:
    category: str | None  # None: the source gave no category
    income: Decimal
    spending: Decimal


@dataclass(frozen=True)
class PayeeTotal:
    name: str
    spending: Decimal


@dataclass(frozen=True)
class HiddenAccountTotal:
    """Money moved between one account left out of reports and those still in them."""

    account_id: UUID
    name: str
    moved_in: Decimal  # from the hidden account into the reports: income
    moved_out: Decimal  # from the reports into the hidden account: spending


@dataclass(frozen=True)
class Flow:
    """Income or spending: one posting outside the reports, negated."""

    transaction_id: UUID
    day: date  # the booking day, on which it is valued
    # The shown asset or liability account its transaction posts to (not hidden, not In
    # transit), first by position: whose money it is. A transfer's settlement posts to none,
    # so its fee is the transfer's sending account's.
    account_id: UUID | None
    account_name: str | None
    instrument_id: UUID
    instrument_code: str
    quantity: Decimal  # in the instrument; positive is income
    amount: Decimal | None  # in the report currency; None without a price or FX rate
    category: str | None  # the effective category
    has_owner_category: bool  # the owner's category decides it, so splits don't apply
    source_category: str | None
    income_kind: str | None
    owner_category: str | None
    payee: str | None  # the counterparty, else the description
    description: str
    counterparty_name: str | None
    include_in_spending: bool | None  # always None for a move to or from a hidden account
    # The source marks it money back for an earlier payment: negative spending. Never a move.
    refund: bool
    # The hidden account a move crossed to or from; None for any other flow.
    hidden_account_id: UUID | None
    hidden_account_name: str | None


@dataclass(frozen=True)
class CashFlow:
    start: date
    end: date
    bucket: Bucket
    currency: str  # the report currency's code
    income: Decimal  # the holdings' gains included
    spending: Decimal  # positive: what went out
    net: Decimal  # income less spending
    # Flows, and holdings in any period, left out for lack of a price or an FX rate.
    missing_count: int
    periods: list[PeriodTotal]  # every period of the range, in order
    # Largest spending first; the gains under "investment" and "fx", as income.
    categories: list[CategoryTotal]
    payees: list[PayeeTotal]  # the TOP_PAYEES largest, by spending
    hidden_accounts: list[HiddenAccountTotal]  # by name; their moves are flows like any other
    # What else explains net worth's change over the range: net worth's change is net plus
    # moved in kind, coins spent on non-trade fees and unexplained, less not spending, plus
    # what missing_count leaves out (investment returns design §4.6).
    reconciliation: Reconciliation


# Each amount and share is rounded once to the reports' scale (report_scale).
_SHARE_UNIT = Decimal(1).scaleb(-REPORT_PLACES)

# Each flow valued on its booking day, once per instrument and day, not once per posting, in
# the currency bound as `:currency`: money at the day's FX rate, another asset as net worth
# values a holding (valuation.UNIT_VALUE_LATERAL), at its latest price on or before the day
# converted at the day's rate. The owner's category is read once per flow, in `base`, and the
# effective category decided from it in the final select (income-categories design §4.2).
_FLOWS = (
    "with"
    + HIDDEN_LEGS_SQL
    + """,
    base as (
      select t.id as transaction_id, t.booking_date as day, p.position, p.instrument_id,
        -p.quantity as quantity, """
    + HIDDEN_ACCOUNT_SQL
    + """ as hidden_id,
        t.category as source_category, t.income_kind,
        """
    + OWNER_CATEGORY_SQL
    + """ as owner_category,
        coalesce(nullif(t.counterparty_name, ''), nullif(t.description, '')) as payee,
        t.description, t.counterparty_name,
        case when """
    + MOVE_SQL
    + """ then null else t.include_in_spending end as include_in_spending,
        t.refund and not """
    + MOVE_SQL
    + """ as refund
      from finance.postings p
      join finance.transactions t on t.id = p.transaction_id
      join finance.accounts a on a.id = p.account_id
      join finance.instruments i on i.id = p.instrument_id
      where t.booking_date between :start and :end and """
    + FLOW_POSTING_SQL
    + """
    ),
    valuations as (
      select k.instrument_id, k.day, uv.unit_value
      from (select distinct base.instrument_id, base.day from base) k
      join finance.instruments i on i.id = k.instrument_id
      left join lateral """
    + UNIT_VALUE_LATERAL.format(instrument="i", day="k.day")
    + """ uv on true
    )
    select base.transaction_id, base.day,
      coalesce(own.id, sender.id) as account_id, coalesce(own.name, sender.name) as account_name,
      base.instrument_id, i.symbol as instrument_code, base.quantity,
      round(base.quantity * valuations.unit_value, """
    + str(REPORT_PLACES)
    + """) as amount,
      coalesce(base.owner_category,
               case when base.quantity > 0 and not base.refund then base.income_kind end,
               base.source_category) as category,
      base.owner_category is not null as has_owner_category,
      base.source_category, base.income_kind, base.owner_category, base.payee,
      base.description, base.counterparty_name, base.include_in_spending, base.refund,
      base.hidden_id as hidden_account_id, hidden.name as hidden_account_name
    from base
    join valuations
      on valuations.instrument_id = base.instrument_id and valuations.day = base.day
    join finance.instruments i on i.id = base.instrument_id
    left join finance.accounts hidden on hidden.id = base.hidden_id
    -- Whose money it is: the first shown account its transaction posts to.
    left join lateral (
      select a.id, a.name
      from finance.postings ap
      join finance.accounts a on a.id = ap.account_id
      where ap.transaction_id = base.transaction_id
        and a.ledger_type in ('asset', 'liability')
        and a.id <> all(:excluded) and a.id is distinct from :in_transit
      order by ap.position
      limit 1
    ) own on true
    -- A transfer's settlement posts to no shown account: its fee is the sending account's.
    left join lateral (
      select a.id, a.name
      from finance.transfers st
      join finance.accounts a on a.id = st.from_account_id
      where st.settlement_transaction_id = base.transaction_id
      limit 1
    ) sender on own.id is null
    order by base.day, base.transaction_id, base.position
"""
)


async def _splits(
    session: AsyncSession, transaction_ids: Collection[UUID]
) -> dict[UUID, list[tuple[str, Decimal]]]:
    """Each transaction's category splits, in order."""
    s = models.TransactionCategorySplit
    rows = await session.execute(
        select(s.transaction_id, s.category, s.quantity)
        # One array parameter, not one per id: a long range can hold more transactions than
        # a statement takes parameters.
        .where(
            s.transaction_id
            == any_(bindparam("ids", list(transaction_ids), type_=ARRAY(PG_UUID(as_uuid=True))))
        )
        .order_by(s.transaction_id, s.position)
    )
    splits: dict[UUID, list[tuple[str, Decimal]]] = defaultdict(list)
    for row in rows:
        splits[row.transaction_id].append((row.category, row.quantity))
    return splits


def _by_category(
    amount: Decimal, category: str | None, splits: list[tuple[str, Decimal]]
) -> list[tuple[str | None, Decimal]]:
    """The amount shared between its transaction's category splits, in their proportions;
    the last takes what rounding leaves, so the shares add up to the amount exactly."""
    total = sum((quantity for _, quantity in splits), Decimal(0))
    if not splits or total == 0:
        return [(category, amount)]
    shares: list[tuple[str | None, Decimal]] = []
    left = amount
    for name, quantity in splits[:-1]:
        share = (amount * quantity / total).quantize(_SHARE_UNIT)
        shares.append((name, share))
        left -= share
    shares.append((splits[-1][0], left))
    return shares


def counts_as_income(flow: Flow) -> bool:
    """Income, not spending: positive, and no refund (a refund is negative spending)."""
    return flow.amount is not None and flow.amount > 0 and not flow.refund


def not_spending(entries: Iterable[Flow]) -> Decimal:
    """What spending leaves out because the source marks it not spending (include_in_spending
    false): what it would have counted, an outflow as a positive figure."""
    left_out = Decimal(0)
    for e in entries:
        if e.amount is not None and not counts_as_income(e) and e.include_in_spending is False:
            left_out -= e.amount
    return left_out


async def flows(
    session: AsyncSession,
    start: date,
    end: date,
    excluded: Collection[UUID],
    *,
    currency_id: UUID | None = None,
) -> list[Flow]:
    """Every flow from start to end, both included, by day, valued in the currency (by
    default the setting).

    A posting on one of the `excluded` accounts, or on In transit for a side of a transfer
    to or from one, is a flow naming it; a transaction wholly on their side is none
    (flow_postings.py).
    """
    require_series_range(start, end)
    if currency_id is None:
        currency_id = (await report_currency(session, None)).id
    system = await system_account_ids(session)
    rows = await session.execute(
        text(_FLOWS).bindparams(
            *flow_bindparams(), bindparam("currency", type_=PG_UUID(as_uuid=True))
        ),
        {"start": start, "end": end, "currency": currency_id} | flow_params(system, excluded),
    )
    return [Flow(**row) for row in rows.mappings()]


async def cash_flow(
    session: AsyncSession,
    start: date,
    end: date,
    bucket: Bucket = "month",
    excluded: Collection[UUID] = (),
    *,
    currency: ReportCurrency | None = None,
) -> CashFlow:
    """Income and spending from start to end, both included, in the currency (by default the
    setting).

    Every flow counts alike in the totals, periods, categories and payees, a move to or
    from one of the `excluded` accounts too (`flows`); the moves are also totalled by hidden
    account. Spending the source itself marks as not spending (include_in_spending false) is
    left out, which never applies to a move. The holdings' gains in each period are income
    in it, under the categories "investment" and "fx" (investment returns design §4.4).
    """
    currency = currency or await report_currency(session, None)
    entries = await flows(session, start, end, excluded, currency_id=currency.id)
    # The owner's category covers the whole transaction, so its splits are not read.
    splits = await _splits(session, {e.transaction_id for e in entries if not e.has_owner_category})
    zero = Decimal(0)
    income_by_period: dict[date, Decimal] = defaultdict(Decimal)
    spending_by_period: dict[date, Decimal] = defaultdict(Decimal)
    income_by_category: dict[str | None, Decimal] = defaultdict(Decimal)
    spending_by_category: dict[str | None, Decimal] = defaultdict(Decimal)
    spending_by_payee: dict[str, Decimal] = defaultdict(Decimal)
    hidden: dict[UUID, HiddenAccountTotal] = {}
    missing_count = 0
    for entry in entries:
        amount = entry.amount
        if amount is None:
            missing_count += 1
            continue
        period = period_start(entry.day, bucket)
        shares = _by_category(amount, entry.category, splits[entry.transaction_id])
        if counts_as_income(entry):
            income_by_period[period] += amount
            for category, share in shares:
                income_by_category[category] += share
        elif entry.include_in_spending is not False:
            spending_by_period[period] -= amount
            for category, share in shares:
                spending_by_category[category] -= share
            if entry.payee is not None:
                spending_by_payee[entry.payee] -= amount
        # A move is never a refund nor left out (its include_in_spending is None), so it was
        # counted above as income or spending by its sign.
        if entry.hidden_account_id is not None:
            total = hidden.get(entry.hidden_account_id) or HiddenAccountTotal(
                entry.hidden_account_id, entry.hidden_account_name or "", zero, zero
            )
            hidden[entry.hidden_account_id] = HiddenAccountTotal(
                total.account_id,
                total.name,
                total.moved_in + max(amount, zero),
                total.moved_out + max(-amount, zero),
            )

    gains = await holding_gains(session, start, end, bucket, excluded, currency_id=currency.id)
    for gain in gains.gains:
        income_by_period[period_start(gain.period, bucket)] += gain.amount
        income_by_category[gain.category] += gain.amount
    missing_count += holdings_left_out(gains)

    categories = [
        CategoryTotal(category, income_by_category[category], spending_by_category[category])
        for category in income_by_category.keys() | spending_by_category.keys()
    ]
    categories.sort(key=lambda c: (-c.spending, -c.income, c.category or ""))
    payees = sorted(spending_by_payee.items(), key=lambda item: (-item[1], item[0]))
    income = sum(income_by_period.values(), zero)
    spending = sum(spending_by_period.values(), zero)
    return CashFlow(
        start=start,
        end=end,
        bucket=bucket,
        currency=currency.code,
        income=income,
        spending=spending,
        net=income - spending,
        missing_count=missing_count,
        periods=[
            PeriodTotal(period, income_by_period[period], spending_by_period[period])
            for period in periods_of(start, end, bucket)
        ],
        categories=categories,
        payees=[PayeeTotal(name, spending) for name, spending in payees[:TOP_PAYEES]],
        hidden_accounts=sorted(hidden.values(), key=lambda h: (h.name, h.account_id)),
        reconciliation=replace(gains.reconciliation, not_spending=not_spending(entries)),
    )
