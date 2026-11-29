"""What a holding's gain is computed from (investment returns design §4.2, §4.3): the
postings of the transactions that move a holding, each valued at the market on its day, and
the holdings' values at the ends of the periods.

A posting's side is where its account stands in the reports, as valuation and flow_postings
see it: the excluded accounts are hidden, and so is what In transit holds for a transfer to
or from one of them (valuation leaves it out of In transit's balance). A hidden instrument's
postings are left out, as valuation leaves them out.

A hybrid account's snapshots are events too (drift): the change of quantity they make that
no posting explains, on the day it shows in valuation, as a Txn of drift legs (one per
snapshot that ends its day, its id the snapshot's). The quantity mirrors v1_balances_asof's
rule exactly: on a day, a hybrid holding holds its latest snapshot (of the latest day, then
moment, then recording) plus the postings booked by the day that occurred after the
snapshot's moment; without one, its postings booked by the day. So the legs and drift legs
booked between two days are exactly the change of the holding's quantity between them.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import Date, Row, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from lararium.modules.finance.flow_postings import (
    CORPORATE_ACTION_SQL,
    FEE_MIRROR_SQL,
    FLOW_POSTING_SQL,
    HIDDEN_LEGS_SQL,
    TRADE_SQL,
    flow_bindparams,
    flow_params,
)
from lararium.modules.finance.system_accounts import system_account_ids
from lararium.modules.finance.valuation import (
    HIDDEN_TRANSFER_SQL,
    UNIT_VALUE_LATERAL,
    holdings_on_days,
)

Side = Literal["holding", "snapshots", "outside", "opening", "hidden"]
# holding: a shown asset/liability account not in snapshots mode, or In transit;
# snapshots: a shown account in snapshots mode; outside: income/expense/equity other than
# Opening balances (Unassigned included); opening: Opening balances; hidden: an excluded account.


@dataclass(frozen=True)
class Leg:
    position: int
    account_id: UUID
    side: Side
    instrument_id: UUID
    fiat: bool
    quantity: Decimal
    unit: Decimal | None  # cost_per_unit, else price_per_unit
    unit_instrument_id: UUID | None
    unit_is_cost: bool
    is_fee: bool
    market: Decimal | None  # one unit of instrument_id in the report currency, on the day
    unit_market: Decimal | None  # one unit of unit_instrument_id, on the day
    # The booking day of the transaction the leg is posted in: the Txn's day, but in a
    # corporate action whose rows are booked on several days, its own row's. The event's
    # legs are valued together, and each leg counts in the period holding its day (none, if
    # no period does).
    day: date
    # Of its own row's transaction, as the flow SQL decides (flow_postings), so the gains and
    # cashflow.flows read one definition: a flow's posting (FLOW_POSTING_SQL), a fee's
    # mirror (FEE_MIRROR_SQL), and whether that transaction is a trade (TRADE_SQL).
    flow: bool
    fee_mirror: bool
    trade: bool
    # A hybrid account's snapshot drift (the change of quantity no posting explains), on the
    # holding side, without a unit, valued at market on its day.
    drift: bool = False


@dataclass(frozen=True)
class Txn:
    id: UUID
    day: date
    occurred_at: datetime
    income_kind: str | None
    include_in_spending: bool | None
    # The corporate action, one per event: "ibkr:<account id>:<actionID>", whose rows are
    # merged into one Txn, or "trading212:<transaction id>" (one fill, never merged).
    corporate_action: str | None
    legs: tuple[Leg, ...]


@dataclass(frozen=True)
class HoldingKey:
    account_id: UUID
    instrument_id: UUID


@dataclass(frozen=True)
class Boundary:  # a holding's value at the end of a day
    quantity: Decimal
    value: Decimal | None
    balance_mode: str
    snapshot_date: date | None


@dataclass(frozen=True)
class HoldingInfo:
    account_name: str
    symbol: str
    kind: str  # instrument kind
    balance_mode: str


@dataclass(frozen=True)
class Events:
    txns: list[Txn]  # booking order: day, occurred_at, id
    boundaries: dict[date, dict[HoldingKey, Boundary]]
    holdings: dict[HoldingKey, HoldingInfo]
    report_currency_id: UUID


# Where the posting `p` (on account `a`, of transaction `t`) stands. In transit is hidden on
# a transaction valuation leaves out of its balance (the same HIDDEN_TRANSFER_SQL).
_SIDE_SQL = (
    """(case
    when a.id = any(:excluded) then 'hidden'
    when a.id is not distinct from :in_transit then
        case when """
    + HIDDEN_TRANSFER_SQL
    + """ then 'hidden' else 'holding' end
    when a.ledger_type in ('asset', 'liability') then
      case when a.balance_mode = 'snapshots' then 'snapshots' else 'holding' end
    when a.id is not distinct from :opening then 'opening'
    else 'outside'
  end)"""
)

# Every posting, but a hidden instrument's, of the transactions booked first..last that move
# a holding, in booking order, each with its instrument's and its unit's value on the day.
# An IBKR corporate action is read whole: every row of an action (in its IBKR account) with
# a row booked first..last, those booked outside the range too, so its legs still cancel.
# Each posting carries the flow SQL's verdicts on it, within its own row's transaction.
_LEGS = (
    "with"
    + HIDDEN_LEGS_SQL
    + """
    select * from (
      select l.*, bool_or(l.side in ('holding', 'snapshots'))
          over (partition by l.transaction_id) as moves_holding
      from (
        select t.id as transaction_id, t.booking_date, t.occurred_at, t.income_kind,
          t.include_in_spending, """
    + CORPORATE_ACTION_SQL
    + """ as corporate_action,
          ca.transaction_id is not null as ibkr_action, ca.account_id as action_account_id,
          ca.action_id,
          p.position, p.account_id, a.name as account_name, a.balance_mode::text,
          p.instrument_id, i.symbol, i.kind::text as kind, p.quantity,
          coalesce(p.cost_per_unit, p.price_per_unit) as unit, ui.id as unit_instrument_id,
          p.cost_per_unit is not null as unit_is_cost, p.is_fee,
          """
    + FLOW_POSTING_SQL
    + " as flow, "
    + FEE_MIRROR_SQL
    + " as fee_mirror, "
    + TRADE_SQL
    + """ as trade,
          """
    + _SIDE_SQL
    + """ as side,
          mv.unit_value as market, umv.unit_value as unit_market
        from finance.transactions t
        join finance.postings p on p.transaction_id = t.id
        join finance.accounts a on a.id = p.account_id
        join finance.instruments i on i.id = p.instrument_id
        left join finance.instruments ui
          on ui.id = coalesce(p.cost_instrument_id, p.price_instrument_id)
        left join finance.ibkr_corporate_actions ca on ca.transaction_id = t.id
        left join lateral """
    + UNIT_VALUE_LATERAL.format(instrument="i", day="t.booking_date")
    + """ mv on true
        left join lateral """
    + UNIT_VALUE_LATERAL.format(instrument="ui", day="t.booking_date")
    + """ umv on true
        where t.status <> 'void' and not i.hidden
          and (
            t.booking_date between :first and :last
            or (ca.action_id is not null and exists (
              select 1 from finance.ibkr_corporate_actions sca
              join finance.transactions st on st.id = sca.transaction_id
              where sca.account_id = ca.account_id and sca.action_id = ca.action_id
                and st.status <> 'void' and st.booking_date between :first and :last
            ))
          )
      ) l
    ) m
    where m.moves_holding
    order by m.booking_date, m.occurred_at, m.transaction_id, m.position
"""
)


def _leg(row: Row[Any], position: int) -> Leg:
    return Leg(
        position=position,
        account_id=row.account_id,
        side=cast(Side, row.side),
        instrument_id=row.instrument_id,
        fiat=row.kind == "fiat",
        quantity=row.quantity,
        unit=row.unit,
        unit_instrument_id=row.unit_instrument_id,
        unit_is_cost=row.unit_is_cost,
        is_fee=row.is_fee,
        market=row.market,
        unit_market=row.unit_market,
        day=row.booking_date,
        flow=row.flow,
        fee_mirror=row.fee_mirror,
        trade=row.trade,
    )


def _corporate_action(row: Row[Any]) -> str | None:
    """The corporate action the transaction is a row of, one key per event: IBKR's actionID
    within the IBKR account, else the transaction itself (a Trading 212 fill, or an IBKR row
    without an actionID)."""
    if not row.corporate_action:
        return None
    if row.ibkr_action and row.action_id:
        return f"ibkr:{row.action_account_id}:{row.action_id}"
    source = "ibkr" if row.ibkr_action else "trading212"
    return f"{source}:{row.transaction_id}"


async def load_events(
    session: AsyncSession,
    first: date,
    last: date,
    boundary_days: Sequence[date],
    excluded: Collection[UUID],
    *,
    currency_id: UUID,
) -> Events:
    """The transactions booked first..last that move a holding (with the rest of each IBKR
    corporate action they are rows of), valued in the currency, and the holdings' values at
    the end of each of the boundary days."""
    system = await system_account_ids(session)
    rows = await session.execute(
        text(_LEGS).bindparams(
            *flow_bindparams(),
            bindparam("opening", type_=PG_UUID(as_uuid=True)),
            bindparam("currency", type_=PG_UUID(as_uuid=True)),
            bindparam("first", type_=Date),
            bindparam("last", type_=Date),
        ),
        flow_params(system, excluded)
        | {
            "opening": system.get("opening_balances"),
            "currency": currency_id,
            "first": first,
            "last": last,
        },
    )

    holdings: dict[HoldingKey, HoldingInfo] = {}
    # Each Txn's head (the earliest row of its action) and legs, by what it is merged on.
    heads: dict[str | UUID, Row[Any]] = {}
    legs: dict[str | UUID, list[Leg]] = {}
    # The positions of the transaction a merged Txn's legs come from start after the legs
    # it has so far, so they stay unique: offset by the largest position yet, plus one.
    offsets: dict[UUID, int] = {}
    for row in rows:
        merge_key = _corporate_action(row) or row.transaction_id
        heads.setdefault(merge_key, row)
        txn_legs = legs.setdefault(merge_key, [])
        if row.transaction_id not in offsets:
            offsets[row.transaction_id] = txn_legs[-1].position + 1 if txn_legs else 0
        txn_legs.append(_leg(row, offsets[row.transaction_id] + row.position))
        if row.side in ("holding", "snapshots"):
            holdings.setdefault(
                HoldingKey(row.account_id, row.instrument_id),
                HoldingInfo(row.account_name, row.symbol, row.kind, row.balance_mode),
            )
    txns = [
        Txn(
            id=head.transaction_id,
            day=head.booking_date,
            occurred_at=head.occurred_at,
            income_kind=head.income_kind,
            include_in_spending=head.include_in_spending,
            corporate_action=_corporate_action(head),
            legs=tuple(legs[key]),
        )
        for key, head in heads.items()
    ]
    drifts = await _drift_txns(session, first, last, excluded, currency_id, holdings)
    if drifts:
        txns = sorted(txns + drifts, key=lambda t: (t.day, t.occurred_at, t.id))

    on_days = await holdings_on_days(session, boundary_days, excluded, currency_id=currency_id)
    boundaries = {
        day: {
            HoldingKey(h.account_id, h.instrument_id): Boundary(
                h.quantity, h.value, h.balance_mode, h.snapshot_date
            )
            for h in day_holdings
        }
        for day, day_holdings in on_days.items()
    }
    # The holdings at a boundary that no leg is on.
    unseen = {
        HoldingKey(h.account_id, h.instrument_id): h
        for day_holdings in on_days.values()
        for h in day_holdings
        if HoldingKey(h.account_id, h.instrument_id) not in holdings
    }
    kinds = await _kinds(session, {h.instrument_id for h in unseen.values()})
    for key, h in unseen.items():
        holdings[key] = HoldingInfo(
            h.account_name, h.symbol, kinds[h.instrument_id], h.balance_mode
        )
    return Events(
        txns=txns, boundaries=boundaries, holdings=holdings, report_currency_id=currency_id
    )


async def _kinds(session: AsyncSession, instrument_ids: Collection[UUID]) -> dict[UUID, str]:
    if not instrument_ids:
        return {}
    rows = await session.execute(
        text("select id, kind from finance.instruments where id = any(:ids)").bindparams(
            bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True)))
        ),
        {"ids": list(instrument_ids)},
    )
    return {row.id: row.kind for row in rows}


# The snapshot each day of a shown hybrid holding ends on (valuation reads that one): the
# latest of its day by moment, then by recording, as v1_balances_asof orders them.
_DAY_SNAPSHOTS = text(
    """
    select distinct on (s.account_id, s.instrument_id, s.as_of_date)
      s.id, s.account_id, s.instrument_id, s.quantity, s.as_of, s.as_of_date,
      a.name as account_name, i.symbol, i.kind::text as kind
    from finance.balance_snapshots s
    join finance.accounts a on a.id = s.account_id
    join finance.instruments i on i.id = s.instrument_id
    where a.balance_mode = 'hybrid' and a.ledger_type in ('asset', 'liability')
      and a.id <> all(:excluded) and not i.hidden
    order by s.account_id, s.instrument_id, s.as_of_date, s.as_of desc, s.recorded_at desc
"""
).bindparams(
    bindparam("excluded", type_=ARRAY(PG_UUID(as_uuid=True))),
)

# Every posting of the holdings, as v1_balances_asof sums them.
_HOLDING_POSTINGS = text(
    """
    select p.account_id, p.instrument_id, p.quantity, t.booking_date, t.occurred_at
    from finance.postings p
    join finance.transactions t on t.id = p.transaction_id
    where t.status <> 'void'
      and (p.account_id, p.instrument_id) in (
        select k.account_id, k.instrument_id
        from unnest(:accounts, :instruments) as k(account_id, instrument_id)
      )
"""
).bindparams(
    bindparam("accounts", type_=ARRAY(PG_UUID(as_uuid=True))),
    bindparam("instruments", type_=ARRAY(PG_UUID(as_uuid=True))),
)

# One unit of each instrument on each day, in the currency.
_UNIT_VALUES = text(
    """
    select k.instrument_id, k.day, uv.unit_value
    from unnest(:instruments, :days) as k(instrument_id, day)
    join finance.instruments i on i.id = k.instrument_id
    left join lateral """
    + UNIT_VALUE_LATERAL.format(instrument="i", day="k.day")
    + """ uv on true
"""
).bindparams(
    bindparam("instruments", type_=ARRAY(PG_UUID(as_uuid=True))),
    bindparam("days", type_=ARRAY(Date)),
    bindparam("currency", type_=PG_UUID(as_uuid=True)),
)

# Enough digits that a sum of quantities is exact, as the database sums them.
_PRECISION = 100


@dataclass(frozen=True)
class _Snapshot:
    id: UUID
    quantity: Decimal
    as_of: datetime
    day: date


@dataclass(frozen=True)
class _Posted:
    quantity: Decimal
    day: date  # booked
    occurred_at: datetime


def _drift_quantities(
    snapshots: Sequence[_Snapshot], postings: Sequence[_Posted], first: date, last: date
) -> list[tuple[int, date, Decimal]]:
    """A hybrid holding's drift on the days first..last: (the snapshot's index, the day, the
    quantity), non-zero only. `snapshots` are the ones each day ends on, by day.

    v1_balances_asof holds, on a day D, the snapshot S of the latest day on or before D plus
    the postings booked by D that occurred after S's moment. What the postings booked by D
    do not explain is then R(D) = S's quantity less the postings booked by D that occurred
    by S's moment (0 before the first snapshot). R changes on a snapshot's day, by the
    snapshot's drift, and on the day that books a posting the last snapshot before that day
    counted (it occurred by its moment): by minus that posting. That change is a drift leg
    on the booking day of the snapshot that took the posting into its drift, the first of
    the snapshots back from the last one that each counted it (the drift of those after it
    is net of it); a snapshot on the booking day has its own drift net of the leg. Such a
    leg is given for any later day, past `last` too, and every snapshot and posting is read
    whatever `last` is, so the legs of a snapshot by `last` are the same whatever `last` is
    (cost_pools splits the snapshot's own day by them)."""
    with localcontext(prec=_PRECISION):
        days = [snap.day for snap in snapshots]
        # Each snapshot's sum of the postings booked by a day that occurred by a moment.
        queries = [(snap.day, snap.as_of, n, 0) for n, snap in enumerate(snapshots)]
        queries += [
            (snap.day - timedelta(days=1), snapshots[n - 1].as_of, n, 1)
            for n, snap in enumerate(snapshots)
            if n
        ]
        sums = _booked_by_occurred_by(postings, queries)
        own: dict[int, Decimal] = {}
        for n, snap in enumerate(snapshots):
            if first <= snap.day <= last:
                before = snapshots[n - 1].quantity - sums[n, 1] if n else Decimal(0)
                own[n] = snap.quantity - sums[n, 0] - before
        absorbed: defaultdict[tuple[int, date], Decimal] = defaultdict(Decimal)
        for posted in postings:
            n = bisect_left(days, posted.day) - 1  # the last snapshot before its booking day
            if not first <= posted.day or n < 0 or posted.occurred_at > snapshots[n].as_of:
                continue
            # The snapshots that counted it, back from that one to one that did not: the
            # first of them took it into its drift, so the count taken back is that one's
            # (the drift of those after it is net of it).
            booked_on = n + 1 if n + 1 < len(days) and days[n + 1] == posted.day else None
            while n and posted.occurred_at <= snapshots[n - 1].as_of:
                n -= 1
            if days[n] <= last:
                absorbed[n, posted.day] -= posted.quantity
                # A snapshot on the booking day: its own drift is net of the count taken back.
                if booked_on in own:
                    own[booked_on] += posted.quantity
        drifts = [(n, snapshots[n].day, q) for n, q in own.items() if q]
        drifts += [(n, day, q) for (n, day), q in absorbed.items() if q]
        drifts.sort(key=lambda d: (d[0], d[1]))
        return drifts


def _booked_by_occurred_by(
    postings: Sequence[_Posted], queries: Sequence[tuple[date, datetime, int, int]]
) -> dict[tuple[int, int], Decimal]:
    """For each query (a day, a moment, its key), the quantity of the postings booked by
    the day that occurred by the moment: postings added in booking order into a Fenwick tree
    over their moments."""
    moments = sorted({posted.occurred_at for posted in postings})
    tree = [Decimal(0)] * (len(moments) + 1)
    by_day = sorted(postings, key=lambda posted: posted.day)
    sums: dict[tuple[int, int], Decimal] = {}
    added = 0
    for day, moment, *query_key in sorted(queries, key=lambda q: q[0]):
        while added < len(by_day) and by_day[added].day <= day:
            index = bisect_left(moments, by_day[added].occurred_at) + 1
            while index <= len(moments):
                tree[index] += by_day[added].quantity
                index += index & -index
            added += 1
        total, index = Decimal(0), bisect_right(moments, moment)
        while index > 0:
            total += tree[index]
            index -= index & -index
        sums[query_key[0], query_key[1]] = total
    return sums


async def _drift_txns(
    session: AsyncSession,
    first: date,
    last: date,
    excluded: Collection[UUID],
    currency_id: UUID,
    holdings: dict[HoldingKey, HoldingInfo],
) -> list[Txn]:
    """A Txn of drift legs for each snapshot of a shown hybrid holding that has drift
    booked first..last (_drift_quantities, with the legs past `last` of a snapshot by then),
    adding the holdings it is on to `holdings`."""
    snapshot_rows = list(await session.execute(_DAY_SNAPSHOTS, {"excluded": list(excluded)}))
    if not snapshot_rows:
        return []
    snapshots: defaultdict[HoldingKey, list[_Snapshot]] = defaultdict(list)
    infos: dict[HoldingKey, HoldingInfo] = {}
    for row in snapshot_rows:
        key = HoldingKey(row.account_id, row.instrument_id)
        snapshots[key].append(_Snapshot(row.id, row.quantity, row.as_of, row.as_of_date))
        infos[key] = HoldingInfo(row.account_name, row.symbol, row.kind, "hybrid")
    keys = list(snapshots)
    postings: defaultdict[HoldingKey, list[_Posted]] = defaultdict(list)
    for row in await session.execute(
        _HOLDING_POSTINGS,
        {
            "accounts": [key.account_id for key in keys],
            "instruments": [key.instrument_id for key in keys],
        },
    ):
        postings[HoldingKey(row.account_id, row.instrument_id)].append(
            _Posted(row.quantity, row.booking_date, row.occurred_at)
        )

    found: list[tuple[HoldingKey, _Snapshot, date, Decimal]] = []
    for key in keys:
        held = sorted(snapshots[key], key=lambda snap: snap.day)
        for n, day, quantity in _drift_quantities(held, postings[key], first, last):
            found.append((key, held[n], day, quantity))
    if not found:
        return []
    pairs = sorted({(key.instrument_id, day) for key, _, day, _ in found})
    values = {
        (row.instrument_id, row.day): row.unit_value
        for row in await session.execute(
            _UNIT_VALUES,
            {
                "instruments": [instrument for instrument, _ in pairs],
                "days": [day for _, day in pairs],
                "currency": currency_id,
            },
        )
    }
    legs: dict[tuple[HoldingKey, UUID], list[Leg]] = defaultdict(list)
    heads: dict[tuple[HoldingKey, UUID], _Snapshot] = {}
    for key, snap, day, quantity in found:
        holdings.setdefault(key, infos[key])
        txn_legs = legs[key, snap.id]
        heads[key, snap.id] = snap
        txn_legs.append(
            Leg(
                position=len(txn_legs),
                account_id=key.account_id,
                side="holding",
                instrument_id=key.instrument_id,
                fiat=infos[key].kind == "fiat",
                quantity=quantity,
                unit=None,
                unit_instrument_id=None,
                unit_is_cost=False,
                is_fee=False,
                market=values[key.instrument_id, day],
                unit_market=None,
                day=day,
                flow=False,
                fee_mirror=False,
                trade=False,
                drift=True,
            )
        )
    return [
        Txn(
            id=snap.id,
            day=snap.day,
            occurred_at=snap.as_of,
            income_kind=None,
            include_in_spending=None,
            corporate_action=None,
            legs=tuple(legs[group]),
        )
        for group, snap in heads.items()
    ]
