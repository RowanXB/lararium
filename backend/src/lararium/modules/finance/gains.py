"""Each holding's mark-to-market gain over each period, and what else explains the change of
the holdings' value (investment returns design §4.2, §4.3, §4.6). Pure: it reads the events
holding_events loads and touches no database.

A holding's gain over a period is its value at the period's end, less its value the day
before it starts, less what its legs brought in or took out (their contributions), less the
trade fees charged to it. A hybrid account's snapshot drift is a leg too (holding_events), at
market on the day it shows, and its value is unexplained, never gain. A change of quantity
no leg explains even then is valued at the end's unit value and is unexplained too: a
fallback, which the loader leaves at zero. A snapshots account has no gain: what its legs do
not explain of its change is unexplained.

Every quantity change of a holding lands in exactly one place: a contribution matched by a
flow (cashflow.flows counts the other side), a swap's legs that cancel, a trade fee charged
to the traded holding, or a part of the reconciliation (moved in kind, a coin spent on a
non-trade fee, unexplained). So the holdings' change of value is the gains plus the flows
plus the parts, exactly.

Which posting is a flow's, a fee's mirror or a trade's is not decided here: each leg carries
the flow SQL's verdict on it (holding_events, from flow_postings), the one definition.

Amounts are rounded once each, half away from zero as Postgres's round() does, to the
reports' scale (report_scale): a leg's value, a boundary's value, a share of a sum.
Everything else is a sum of those, so it is exact, and the periods add up to the range:
the gains do, and so does the reconciliation, a hybrid account's drift included (each
drift leg counts in the period holding its day).
"""

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal
from uuid import UUID

from lararium.modules.finance.holding_events import Boundary, Events, HoldingKey, Leg, Txn
from lararium.modules.finance.report_scale import REPORT_PLACES

Category = Literal["investment", "fx"]

_UNIT = Decimal(1).scaleb(-REPORT_PLACES)
# Enough digits that a product of a quantity, a unit and a rate (an inverse rate has twenty)
# is exact before it is rounded once.
_PRECISION = 100
_HELD = ("holding", "snapshots")
_ZERO = Decimal(0)


@dataclass(frozen=True)
class HoldingGain:
    key: HoldingKey
    period: date  # the period's first day
    category: Category
    amount: Decimal  # fees already taken off
    fees: Decimal  # the trade fees charged to it, positive


@dataclass(frozen=True)
class Reconciliation:
    moved_in_kind: Decimal
    non_trade_coin_fees: Decimal  # negative
    unexplained: Decimal
    not_spending: Decimal  # filled by the reports from flows, 0 here


@dataclass(frozen=True)
class Gains:
    gains: list[HoldingGain]  # non-zero only (an amount or fees), by period then key
    reconciliation: Reconciliation
    # The holdings left out of a period (its first day) for lack of a price or an FX rate.
    missing: frozenset[tuple[HoldingKey, date]]
    # Each holding's trade fees charged over the range, positive, the periods left out
    # included (an account in snapshots mode has none, as it has no gain): a report's fees
    # are every trade fee, whether its holding's gain is known.
    fees: dict[HoldingKey, Decimal]

    @property
    def missing_count(self) -> int:  # holding-periods left out
        return len(self.missing)


def _round(amount: Decimal) -> Decimal:
    return amount.quantize(_UNIT, rounding=ROUND_HALF_UP)


def _times(quantity: Decimal, per_unit: Decimal | None) -> Decimal | None:
    return None if per_unit is None else _round(quantity * per_unit)


def _total(values: Iterable[Decimal | None]) -> Decimal | None:
    total = _ZERO
    for value in values:
        if value is None:
            return None
        total += value
    return total


def _share(amount: Decimal, weights: Sequence[Decimal]) -> list[Decimal]:
    """The amount shared in proportion to the weights; the last takes what rounding leaves,
    so the shares add up to the amount exactly. With no weight, the last takes it all."""
    whole = sum(weights, _ZERO)
    if whole == 0:
        return [_ZERO] * (len(weights) - 1) + [amount]
    shares = [_round(amount * weight / whole) for weight in weights[:-1]]
    return [*shares, amount - sum(shares, _ZERO)]


def _market_value(leg: Leg, report_currency_id: UUID) -> Decimal | None:
    """The leg at the day's market: the report currency at its quantity (rate 1)."""
    if leg.instrument_id == report_currency_id:
        return _round(leg.quantity)
    return _times(leg.quantity, leg.market)


def _unit_value(leg: Leg, report_currency_id: UUID) -> Decimal | None:
    """The leg at its unit (a cost or a price per unit) in the unit's instrument."""
    assert leg.unit is not None
    if leg.unit_instrument_id == report_currency_id:
        return _round(leg.quantity * leg.unit)
    return _times(leg.quantity * leg.unit, leg.unit_market)


def swap_legs(txn: Txn) -> list[Leg] | None:
    """A transaction's non-fee legs on holdings, when they are in two or more instruments
    and something is swapped for something: a corporate action, or legs both arriving and
    departing. Two instruments arriving (or leaving) together are each moved in kind."""
    legs = [leg for leg in txn.legs if leg.side in _HELD and not leg.is_fee]
    if len({leg.instrument_id for leg in legs}) < 2:
        return None
    if txn.corporate_action is not None:
        return legs
    both = any(leg.quantity > 0 for leg in legs) and any(leg.quantity < 0 for leg in legs)
    return legs if both else None


def _trade_targets(txn: Txn) -> list[Leg]:
    """The legs a trade's fees are charged to: on holdings, not money, with a unit."""
    return [
        leg
        for leg in txn.legs
        if leg.trade
        and leg.side in _HELD
        and not leg.fiat
        and leg.unit is not None
        and not leg.is_fee
    ]


def trade_fees(txn: Txn) -> list[Leg]:
    """A trade's fees paid from a holding (§4.3), when it has a leg to charge them to."""
    if not _trade_targets(txn):
        return []
    return [leg for leg in txn.legs if leg.trade and leg.is_fee and leg.side in _HELD]


def leg_values(txn: Txn, report_currency_id: UUID) -> dict[int, Decimal | None]:
    """Each leg's value in the report currency, by position (§4.2): a holding's leg's value
    is its contribution. None where a price or rate it needs is missing."""
    with localcontext(prec=_PRECISION):
        values: dict[int, Decimal | None] = {}
        for leg in txn.legs:
            if leg.instrument_id == report_currency_id:
                values[leg.position] = _round(leg.quantity)
            elif leg.unit is not None and not leg.is_fee:
                values[leg.position] = _unit_value(leg, report_currency_id)
            else:
                values[leg.position] = _market_value(leg, report_currency_id)
        swap = swap_legs(txn)
        if swap is not None:
            _value_swap(txn, swap, values, report_currency_id)
        elif txn.corporate_action is not None:
            # On one instrument (a split): value is neither added nor taken.
            for leg in txn.legs:
                if not leg.fiat and not leg.is_fee:
                    values[leg.position] = _ZERO
        return values


def _value_swap(
    txn: Txn, swap: list[Leg], values: dict[int, Decimal | None], report_currency_id: UUID
) -> None:
    """A swap's legs, valued so they add up to what the transaction's flows bring in (zero,
    unless the source posts a rounding as a flow), in §4.2's order: the report currency at
    its quantity; a leg with a unit by it. Then, in a corporate action, every arriving leg
    at market (cash at FX, securities at their price), the departing legs taking the rest
    (with none, the arriving securities). Else a departing leg at market while arriving
    legs are left, and the legs left take the rest. The rest is shared by market value. With
    no leg left, the last leg valued by its unit takes the residual."""
    target = _total(
        -value if (value := _market_value(leg, report_currency_id)) is not None else None
        for leg in txn.legs
        if leg.flow and not leg.fee_mirror
    )
    fixed: dict[int, Decimal | None] = {}
    by_unit: list[Leg] = []
    left: list[Leg] = []
    for leg in swap:
        if leg.instrument_id == report_currency_id:
            fixed[leg.position] = _round(leg.quantity)
        elif leg.unit is not None:
            fixed[leg.position] = _unit_value(leg, report_currency_id)
            by_unit.append(leg)
        else:
            left.append(leg)

    if txn.corporate_action is not None:
        rest = [leg for leg in left if leg.quantity < 0] or [leg for leg in left if not leg.fiat]
        # A delisted security has no price left: what departs then shares by quantity.
        weights = _weights(rest) or [leg.quantity for leg in rest]
    else:
        rest = [leg for leg in left if leg.quantity > 0] or left
        weights = _weights(rest)
    taking = {leg.position for leg in rest}
    for leg in left:
        if leg.position not in taking:
            fixed[leg.position] = _market_value(leg, report_currency_id)
    values.update(fixed)
    known = _total(fixed.values())

    if not rest:
        if known is not None and target is not None and known != target:
            last = (by_unit or swap)[-1]
            values[last.position] = (fixed[last.position] or _ZERO) + target - known
        return
    if known is None or target is None or weights is None:
        for leg in rest:
            values[leg.position] = None
        return
    for leg, share in zip(rest, _share(target - known, weights), strict=True):
        values[leg.position] = share


def _weights(legs: list[Leg]) -> list[Decimal] | None:
    """The legs' market values, unrounded; None if any has no market."""
    if any(leg.market is None for leg in legs):
        return None
    return [leg.quantity * (leg.market or _ZERO) for leg in legs]


def fee_shares(txn: Txn, values: dict[int, Decimal | None]) -> dict[int, Decimal]:
    """The trade fees (§4.3) charged to each traded leg, by position, positive: shared by the
    legs' absolute values, the last taking what rounding leaves. A fee without a value is
    left out (the traded holdings then have none either)."""
    targets = _trade_targets(txn)
    fees = trade_fees(txn)
    if not fees:
        return {}
    with localcontext(prec=_PRECISION):
        total = -sum((v for leg in fees if (v := values[leg.position]) is not None), _ZERO)
        valued = [leg for leg in targets if values[leg.position] is not None]
        if not valued:
            return {targets[-1].position: total}
        weights = [abs(values[leg.position] or _ZERO) for leg in valued]
        return {
            leg.position: share for leg, share in zip(valued, _share(total, weights), strict=True)
        }


@dataclass
class _Period:  # a holding's legs in one period
    value: Decimal = _ZERO  # the drift's included
    quantity: Decimal = _ZERO
    fees: Decimal = _ZERO
    drift: Decimal = _ZERO  # the drift legs' value: unexplained
    missing: bool = False


@dataclass
class _Part:  # a transaction's reconciliation in one period
    keys: set[HoldingKey] = field(default_factory=lambda: set[HoldingKey]())
    moved_in_kind: Decimal | None = _ZERO
    coin_fees: Decimal = _ZERO


def compute_gains(events: Events, periods: Sequence[tuple[date, date]]) -> Gains:
    """The gains of each holding in each period (first and last day, both included, in
    order), and the reconciliation over all of them. `events.boundaries` holds each period's
    end and the day before its start."""
    with localcontext(prec=_PRECISION):
        return _compute(events, periods)


def _compute(events: Events, periods: Sequence[tuple[date, date]]) -> Gains:
    report = events.report_currency_id
    starts = [start for start, _ in periods]

    def period_of(day: date) -> int | None:
        index = bisect_right(starts, day) - 1
        return index if index >= 0 and day <= periods[index][1] else None

    legs: dict[tuple[HoldingKey, int], _Period] = defaultdict(_Period)
    fiat: dict[HoldingKey, bool] = {}
    parts: list[tuple[int, _Part]] = []
    for txn in events.txns:
        values = leg_values(txn, report)
        fees = trade_fees(txn)
        for leg in txn.legs:
            if leg.side not in _HELD:
                continue
            key = HoldingKey(leg.account_id, leg.instrument_id)
            fiat.setdefault(key, leg.fiat)
            period = period_of(leg.day)
            if period is None:
                continue
            held = legs[key, period]
            held.quantity += leg.quantity
            value = values[leg.position]
            if value is None:
                held.missing = True
            else:
                held.value += value
                if leg.drift:
                    held.drift += value
        by_position = {leg.position: leg for leg in txn.legs}
        fee_unknown = any(values[leg.position] is None for leg in fees)
        for position, share in fee_shares(txn, values).items():
            target = by_position[position]
            if (period := period_of(target.day)) is not None:
                legs[HoldingKey(target.account_id, target.instrument_id), period].fees += share
        if fee_unknown:
            for target in _trade_targets(txn):
                if (period := period_of(target.day)) is not None:
                    legs[HoldingKey(target.account_id, target.instrument_id), period].missing = True
        parts += _parts(txn, values, {leg.position for leg in fees}, period_of, report)

    gains: list[HoldingGain] = []
    missing: set[tuple[HoldingKey, int]] = set()
    charged: dict[HoldingKey, Decimal] = defaultdict(Decimal)  # each holding's trade fees
    unexplained = _ZERO
    for period, (start, end) in enumerate(periods):
        before = _boundaries(events, start - timedelta(days=1))
        after = _boundaries(events, end)
        keys = set(events.holdings) | set(before) | set(after)
        keys |= {key for key, p in legs if p == period}
        for key in sorted(keys, key=lambda k: (k.account_id, k.instrument_id)):
            held = legs.get((key, period))
            first, last = before.get(key), after.get(key)
            if held is None and first is None and last is None:
                continue
            held = held or _Period()
            info = events.holdings.get(key)
            mode = info.balance_mode if info else (last or first or _NO_BOUNDARY).balance_mode
            if held.fees and mode != "snapshots":  # a snapshots account has no gain
                charged[key] += _round(held.fees)
            opening, closing = _value(first), _value(last)
            if held.missing or opening is None or closing is None:
                missing.add((key, period))
                continue
            change = closing - opening - held.value - held.fees
            if mode == "snapshots":
                unexplained += change + held.drift
                continue
            # The fallback: a change of quantity no leg explains, a drift leg's included.
            drift = _drift(held.quantity, first, last, opening, closing)
            if drift is None:
                missing.add((key, period))
                continue
            unexplained += held.drift + drift
            amount = change - drift
            if amount or held.fees:
                is_fiat = info.kind == "fiat" if info else fiat.get(key, False)
                gains.append(
                    HoldingGain(
                        key=key,
                        period=start,
                        category="fx" if is_fiat else "investment",
                        amount=_round(amount),
                        fees=_round(held.fees),
                    )
                )

    moved_in_kind = coin_fees = _ZERO
    for period, part in parts:
        if part.moved_in_kind is None or any((key, period) in missing for key in part.keys):
            continue
        moved_in_kind += part.moved_in_kind
        coin_fees += part.coin_fees
    return Gains(
        gains=gains,
        reconciliation=Reconciliation(
            moved_in_kind=_round(moved_in_kind),
            non_trade_coin_fees=_round(coin_fees),
            unexplained=_round(unexplained),
            not_spending=_round(_ZERO),
        ),
        missing=frozenset((key, periods[period][0]) for key, period in missing),
        fees=dict(charged),
    )


_NO_BOUNDARY = Boundary(_ZERO, _ZERO, "transactions", None)


def _boundaries(events: Events, day: date) -> dict[HoldingKey, Boundary]:
    try:
        return events.boundaries[day]
    except KeyError:
        raise ValueError(f"no holdings' values at the end of {day}") from None


def _value(boundary: Boundary | None) -> Decimal | None:
    """A holding's value at a boundary; one it does not hold is worth 0."""
    if boundary is None:
        return _ZERO
    return None if boundary.value is None else _round(boundary.value)


def _drift(
    explained: Decimal,
    first: Boundary | None,
    last: Boundary | None,
    opening: Decimal,
    closing: Decimal,
) -> Decimal | None:
    """The change of quantity no leg explains, at the end's unit value, else the start's;
    None if it has neither. A fallback: a hybrid account's snapshots are drift legs, so it
    is zero but for what valuation drops without a leg (an account closed while holding)."""
    start_quantity = first.quantity if first else _ZERO
    end_quantity = last.quantity if last else _ZERO
    quantity = end_quantity - start_quantity - explained
    if quantity == 0:
        return _ZERO
    if end_quantity != 0:
        return _round(quantity * closing / end_quantity)
    if start_quantity != 0:
        return _round(quantity * opening / start_quantity)
    return None


def _parts(
    txn: Txn,
    values: dict[int, Decimal | None],
    fee_positions: set[int],
    period_of: Callable[[date], int | None],
    report_currency_id: UUID,
) -> list[tuple[int, _Part]]:
    """What of the transaction's legs on holdings, in each period, its flows do not match:
    its coins spent on a non-trade fee, and the rest moved in kind (an arrival or departure
    in kind, an opening balance; or a corporate action's legs in a period its other legs
    are not in). A swap's legs match its flows, and a trade fee is charged to its trade."""
    by_period: dict[int, _Part] = defaultdict(_Part)
    for leg in txn.legs:
        period = period_of(leg.day)
        if period is None or leg.drift:  # a drift leg's value is unexplained
            continue
        if leg.side in _HELD and leg.position not in fee_positions:
            part = by_period[period]
            part.keys.add(HoldingKey(leg.account_id, leg.instrument_id))
            value = values[leg.position]
            if value is None or part.moved_in_kind is None:
                part.moved_in_kind = None
            elif leg.is_fee and not leg.fiat and txn.income_kind is None:
                part.coin_fees += value
            else:
                part.moved_in_kind += value
        elif leg.flow:
            part = by_period[period]
            value = _market_value(leg, report_currency_id)  # the flow is its negation
            if value is None or part.moved_in_kind is None:
                part.moved_in_kind = None
            else:
                part.moved_in_kind += value
    return list(by_period.items())
