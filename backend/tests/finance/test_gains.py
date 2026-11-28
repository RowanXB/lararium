"""The gains engine (investment returns design §4.2, §4.3, §4.6), without a database: the
transactions and the holdings' boundary values are built here. Amounts, names and dates are
invented."""

import itertools
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from hypothesis import given, settings
from hypothesis import strategies as st

from lararium.modules.finance.gains import (
    Gains,
    Reconciliation,
    compute_gains,
    fee_shares,
    leg_values,
)
from lararium.modules.finance.holding_events import (
    Boundary,
    Events,
    HoldingInfo,
    HoldingKey,
    Side,
    Txn,
)
from lararium.modules.finance.holding_events import Leg as LegRow

GBP, USD, BTC, USDT, BNB, ACME, NEWCO, FUND = (UUID(int=n) for n in range(1, 9))
KIND = {
    GBP: "fiat",
    USD: "fiat",
    BTC: "crypto",
    USDT: "crypto",
    BNB: "crypto",
    ACME: "equity",
    NEWCO: "equity",
    FUND: "fund",
}
(
    BANK,
    BROKER,
    WALLET,
    WALLET_B,
    EXCHANGE,
    IN_TRANSIT,
    HYBRID,
    SNAP,
    UNASSIGNED,
    INCOME,
    EXPENSE,
    OPENING,
    HIDDEN,
) = (UUID(int=100 + n) for n in range(13))
SIDE: dict[UUID, Side] = {
    UNASSIGNED: "outside",
    INCOME: "outside",
    EXPENSE: "outside",
    OPENING: "opening",
    HIDDEN: "hidden",
    SNAP: "snapshots",
}
MODE = {HYBRID: "hybrid", SNAP: "snapshots"}

DAY = date(2026, 3, 10)
BEFORE = DAY - timedelta(days=1)
END = date(2026, 3, 20)
NO_PARTS = Reconciliation(Decimal(0), Decimal(0), Decimal(0), Decimal(0))
CENT = Decimal("0.01")


def r12(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal(1).scaleb(-12), rounding=ROUND_HALF_UP)


def key(account: UUID, instrument: UUID) -> HoldingKey:
    return HoldingKey(account, instrument)


class Prices:
    """One unit of an instrument in the report currency, on a day: the latest entry on or
    before it. The report currency is worth 1."""

    def __init__(
        self, report: UUID, table: Mapping[UUID, Decimal | Mapping[date, Decimal | None]]
    ) -> None:
        self.report = report
        self.table = table

    def on(self, instrument: UUID | None, day: date) -> Decimal | None:
        if instrument is None:
            return None
        if instrument == self.report:
            return Decimal(1)
        entry = self.table.get(instrument)
        if entry is None or isinstance(entry, Decimal):
            return entry
        known = [d for d in entry if d <= day]
        return entry[max(known)] if known else None


@dataclass(frozen=True)
class P:  # a posting to build a leg from
    account: UUID
    instrument: UUID
    quantity: Decimal | str | int
    unit: Decimal | str | None = None
    unit_in: UUID | None = None
    fee: bool = False
    day: date | None = None  # the transaction's, unless given
    # The flow SQL's verdicts, which the loader puts on each leg: here, the tests' own say.
    flow: bool = False
    mirror: bool = False
    drift: bool = False  # a hybrid account's snapshot drift


_ids = itertools.count(1000)


def txn(
    day: date,
    *postings: P,
    prices: Prices,
    income_kind: str | None = None,
    corporate_action: str | None = None,
) -> Txn:
    legs: list[LegRow] = []
    trade = any(KIND[p.instrument] != "fiat" and p.unit is not None for p in postings)
    for position, p in enumerate(postings):
        leg_day = p.day or day
        legs.append(
            LegRow(
                position=position,
                account_id=p.account,
                side=SIDE.get(p.account, "holding"),
                instrument_id=p.instrument,
                fiat=KIND[p.instrument] == "fiat",
                quantity=Decimal(str(p.quantity)),
                unit=None if p.unit is None else Decimal(str(p.unit)),
                unit_instrument_id=p.unit_in,
                unit_is_cost=Decimal(str(p.quantity)) > 0,
                is_fee=p.fee,
                market=prices.on(p.instrument, leg_day),
                unit_market=prices.on(p.unit_in, leg_day),
                day=leg_day,
                flow=p.flow,
                fee_mirror=p.mirror,
                trade=trade,
                drift=p.drift,
            )
        )
    return Txn(
        id=UUID(int=next(_ids)),
        day=day,
        occurred_at=datetime(day.year, day.month, day.day, 12, tzinfo=UTC),
        income_kind=income_kind,
        include_in_spending=None,
        corporate_action=corporate_action,
        legs=tuple(legs),
    )


def book(
    txns: Sequence[Txn],
    prices: Prices,
    days: Sequence[date],
    *,
    opening: Mapping[HoldingKey, Decimal | int] | None = None,
    extra: Callable[[date], Mapping[HoldingKey, Decimal | int]] | None = None,
) -> Events:
    """The events and each day's boundary: a holding's quantity is what it held before the
    transactions plus its legs to the day (a snapshots account's postings are ignored, as
    valuation ignores them), plus `extra` (a snapshot's quantity); valued at the day's price."""
    boundaries: dict[date, dict[HoldingKey, Boundary]] = {}
    keys: set[HoldingKey] = set(opening or {})
    for t in txns:
        keys |= {key(leg.account_id, leg.instrument_id) for leg in t.legs if _held(leg.side)}
    for day in days:
        quantities: dict[HoldingKey, Decimal] = defaultdict(Decimal)
        for k, q in (opening or {}).items():
            quantities[k] += Decimal(q)
        for t in txns:
            for leg in t.legs:
                if leg.side == "holding" and leg.day <= day:
                    quantities[key(leg.account_id, leg.instrument_id)] += leg.quantity
        for k, q in (extra(day) if extra else {}).items():
            quantities[k] += Decimal(q)
            keys.add(k)
        boundaries[day] = {}
        for k, q in quantities.items():
            if q == 0:
                continue
            unit = prices.on(k.instrument_id, day)
            mode = MODE.get(k.account_id, "transactions")
            boundaries[day][k] = Boundary(q, None if unit is None else q * unit, mode, None)
    holdings = {
        k: HoldingInfo(
            "Account", "SYM", KIND[k.instrument_id], MODE.get(k.account_id, "transactions")
        )
        for k in keys
    }
    return Events(
        txns=list(txns), boundaries=boundaries, holdings=holdings, report_currency_id=prices.report
    )


def _held(side: Side) -> bool:
    return side in ("holding", "snapshots")


def amounts(gains: Gains) -> dict[HoldingKey, Decimal]:
    totals: dict[HoldingKey, Decimal] = defaultdict(Decimal)
    for g in gains.gains:
        totals[g.key] += g.amount
    return dict(totals)


def fees(gains: Gains) -> dict[HoldingKey, Decimal]:
    totals: dict[HoldingKey, Decimal] = defaultdict(Decimal)
    for g in gains.gains:
        totals[g.key] += g.fees
    return {k: v for k, v in totals.items() if v}


money = st.decimals(min_value=Decimal("0.01"), max_value=Decimal(10000), places=2)
rate = st.decimals(min_value=Decimal("0.5"), max_value=Decimal(2), places=6)
shares = st.decimals(min_value=Decimal("0.0001"), max_value=Decimal(1000), places=4)


@settings(max_examples=200)
@given(quantity=shares, price=money, fx=rate, fee=money)
def test_buy_at_market_no_gain(quantity: Decimal, price: Decimal, fx: Decimal, fee: Decimal):
    prices = Prices(GBP, {USD: fx, ACME: price * fx})
    buy = txn(
        DAY,
        P(BROKER, ACME, quantity, unit=price, unit_in=USD),
        P(BROKER, USD, -quantity * price),
        P(BROKER, USD, -fee, fee=True),
        P(UNASSIGNED, USD, fee, mirror=True),
        prices=prices,
    )
    events = book([buy], prices, [BEFORE, DAY], opening={key(BROKER, USD): 100000})

    gains = compute_gains(events, [(DAY, DAY)])

    assert amounts(gains) == {key(BROKER, ACME): -r12(fee * fx)}
    assert fees(gains) == {key(BROKER, ACME): r12(fee * fx)}
    assert gains.reconciliation == NO_PARTS
    assert gains.missing_count == 0


@settings(max_examples=200)
@given(quantity=shares, kept=shares, price=money, fx=rate, fee=money)
def test_sell_at_market_realises_nothing_extra(
    quantity: Decimal, kept: Decimal, price: Decimal, fx: Decimal, fee: Decimal
):
    held = quantity + kept
    prices = Prices(GBP, {USD: fx, ACME: price * fx})
    sell = txn(
        DAY,
        P(BROKER, ACME, -quantity, unit=price, unit_in=USD),
        P(BROKER, USD, quantity * price),
        P(BROKER, USD, -fee, fee=True),
        P(UNASSIGNED, USD, fee, mirror=True),
        prices=prices,
    )
    events = book(
        [sell],
        prices,
        [BEFORE, DAY],
        opening={key(BROKER, ACME): held, key(BROKER, USD): 100},
    )

    gains = compute_gains(events, [(DAY, DAY)])

    assert amounts(gains) == {key(BROKER, ACME): -r12(fee * fx)}
    assert gains.reconciliation == NO_PARTS


def test_split_no_gain():
    prices = Prices(GBP, {ACME: {BEFORE: Decimal(50), DAY: Decimal(25)}})
    split = txn(
        DAY,
        P(BROKER, ACME, 100),
        P(UNASSIGNED, ACME, -100),
        prices=prices,
        corporate_action="ibkr:broker:1",
    )

    assert leg_values(split, GBP) == {0: 0, 1: 0}
    gains = compute_gains(
        book([split], prices, [BEFORE, DAY], opening={key(BROKER, ACME): 100}), [(DAY, DAY)]
    )
    assert gains.gains == []
    assert gains.reconciliation == NO_PARTS


def test_merger_legs_cancel():
    prices = Prices(GBP, {USD: Decimal("0.8"), ACME: Decimal(24), NEWCO: Decimal(48)})
    merger = txn(
        DAY,
        P(BROKER, ACME, -100),
        P(UNASSIGNED, ACME, 100),
        P(BROKER, NEWCO, 40),
        P(UNASSIGNED, NEWCO, -40),
        P(BROKER, USD, 700),
        P(UNASSIGNED, USD, -700),
        prices=prices,
        corporate_action="ibkr:broker:7",
    )

    values = leg_values(merger, GBP)
    held = [leg.position for leg in merger.legs if leg.side == "holding"]
    assert sum(values[p] or 0 for p in held) == 0
    # What arrives at market (the cash at FX); the old shares are worth that.
    assert [values[p] for p in held] == [-2480, 1920, 560]
    gains = compute_gains(
        book([merger], prices, [BEFORE, DAY], opening={key(BROKER, ACME): 100}), [(DAY, DAY)]
    )
    assert gains.reconciliation == NO_PARTS
    assert amounts(gains) == {key(BROKER, ACME): 2480 - 2400}


def test_reward_counted_once():
    prices = Prices(GBP, {BTC: Decimal("41234.56")})
    reward = txn(
        DAY,
        P(WALLET, BTC, "0.00123"),
        P(INCOME, BTC, "-0.00123", flow=True),
        prices=prices,
        income_kind="reward",
    )

    assert leg_values(reward, GBP)[0] == Decimal("0.00123") * Decimal("41234.56")
    gains = compute_gains(book([reward], prices, [BEFORE, DAY]), [(DAY, DAY)])
    assert gains.gains == []
    assert gains.reconciliation == NO_PARTS  # a flow: income, not moved in kind


def test_own_transfer_in_kind_cancels():
    later = DAY + timedelta(days=2)
    for table, change in (
        ({BTC: Decimal(40000)}, Decimal(0)),
        ({BTC: {BEFORE: Decimal(40000), DAY: Decimal(41000), later: Decimal(39000)}}, -500),
    ):
        prices = Prices(GBP, table)
        out = txn(DAY, P(WALLET, BTC, "-0.5"), P(IN_TRANSIT, BTC, "0.5"), prices=prices)
        arrive = txn(later, P(IN_TRANSIT, BTC, "-0.5"), P(WALLET_B, BTC, "0.5"), prices=prices)
        events = book(
            [out, arrive], prices, [BEFORE, later], opening={key(WALLET, BTC): Decimal("0.5")}
        )

        gains = compute_gains(events, [(DAY, later)])

        # Only the price's move on the half coin held throughout is gain.
        assert sum(amounts(gains).values(), Decimal(0)) == change
        assert gains.reconciliation == NO_PARTS


def test_spread_lands_on_foreign_currency():
    prices = Prices(GBP, {USD: Decimal("0.79")})  # the reference rate
    conversion = txn(DAY, P(BANK, GBP, -1000), P(BANK, USD, 1250), prices=prices)
    events = book([conversion], prices, [BEFORE, DAY], opening={key(BANK, GBP): 2000})

    gains = compute_gains(events, [(DAY, DAY)])

    assert amounts(gains) == {key(BANK, USD): Decimal("987.5") - 1000}
    assert [g.category for g in gains.gains] == ["fx"]
    assert gains.reconciliation == NO_PARTS


def test_binance_quote_coin_takes_base_value():
    unit = Decimal("66666.66666667")  # 200 USDT for 0.003 BTC, rounded as a convert posts it
    prices = Prices(GBP, {USDT: Decimal("0.8"), BTC: Decimal("53333.33")})
    convert = txn(
        DAY,
        P(EXCHANGE, USDT, -200),
        P(EXCHANGE, BTC, "0.003", unit=unit, unit_in=USDT),
        prices=prices,
    )

    values = leg_values(convert, GBP)

    cost = Decimal("0.003") * unit * Decimal("0.8")
    assert cost == Decimal("160.000000000008")
    assert values == {0: -cost, 1: cost}  # not 200 USDT at market


def test_fee_charged_to_traded_holding():
    prices = Prices(GBP, {USD: Decimal("0.8"), ACME: {DAY: Decimal(80), END: Decimal(88)}})
    buy = txn(
        DAY,
        P(BROKER, ACME, 10, unit=100, unit_in=USD),
        P(BROKER, USD, -1000),
        P(BROKER, USD, -2, fee=True),
        P(UNASSIGNED, USD, 2, mirror=True),
        prices=prices,
    )
    events = book([buy], prices, [BEFORE, END], opening={key(BROKER, USD): 5000})

    assert fee_shares(buy, leg_values(buy, GBP)) == {0: Decimal("1.6")}
    gains = compute_gains(events, [(DAY, END)])

    assert amounts(gains) == {key(BROKER, ACME): 880 - 800 - Decimal("1.6")}
    assert fees(gains) == {key(BROKER, ACME): Decimal("1.6")}


def test_bnb_fee_not_bnb_loss():
    prices = Prices(GBP, {USDT: Decimal("0.8"), BTC: Decimal(48000), BNB: Decimal(480)})
    trade = txn(
        DAY,
        P(EXCHANGE, BTC, "0.01", unit=60000, unit_in=USDT),
        P(EXCHANGE, USDT, -600),
        P(EXCHANGE, BNB, "-0.002", fee=True),
        P(UNASSIGNED, BNB, "0.002", mirror=True),
        prices=prices,
    )
    events = book(
        [trade], prices, [BEFORE, DAY], opening={key(EXCHANGE, USDT): 1000, key(EXCHANGE, BNB): 1}
    )

    gains = compute_gains(events, [(DAY, DAY)])

    assert amounts(gains) == {key(EXCHANGE, BTC): Decimal("-0.96")}
    assert gains.reconciliation == NO_PARTS  # not a non-trade coin fee


def test_hybrid_drift_is_unexplained():
    prices = Prices(GBP, {ACME: {BEFORE: Decimal(50), END: Decimal(55)}})
    events = book(
        [],
        prices,
        [BEFORE, END],
        opening={key(HYBRID, ACME): 10},
        extra=lambda day: {key(HYBRID, ACME): 2} if day == END else {},
    )

    gains = compute_gains(events, [(DAY, END)])

    assert amounts(gains) == {key(HYBRID, ACME): 50}
    assert gains.reconciliation == Reconciliation(Decimal(0), Decimal(0), Decimal(110), Decimal(0))


def test_drift_leg_is_unexplained_on_its_day():
    """A hybrid account's snapshot drift is valued on its day and is unexplained, never gain;
    only the price's move after it is gain. Without a price on its day it is missing."""
    prices = Prices(GBP, {ACME: {BEFORE: Decimal(50), END: Decimal(55)}})
    drift = txn(DAY, P(HYBRID, ACME, 2, drift=True), prices=prices)
    events = book([drift], prices, [BEFORE, END], opening={key(HYBRID, ACME): 10})

    gains = compute_gains(events, [(DAY, END)])

    # 12 shares from 50 to 55; the 2 the snapshot added were worth 100 on its day.
    assert amounts(gains) == {key(HYBRID, ACME): 60}
    assert gains.reconciliation == Reconciliation(Decimal(0), Decimal(0), Decimal(100), Decimal(0))

    unpriced = Prices(GBP, {ACME: {END: Decimal(55)}})
    drift = txn(DAY, P(HYBRID, ACME, 2, drift=True), prices=unpriced)
    events = book([drift], prices, [BEFORE, END], opening={key(HYBRID, ACME): 10})
    gains = compute_gains(events, [(DAY, END)])
    assert (gains.gains, gains.missing_count) == ([], 1)
    assert gains.reconciliation == NO_PARTS


def test_snapshots_account_unexplained_only():
    prices = Prices(GBP, {FUND: {BEFORE: Decimal(10), END: Decimal(11)}})
    move = txn(DAY, P(BANK, GBP, -50), P(SNAP, GBP, 50), prices=prices)
    events = book(
        [move],
        prices,
        [BEFORE, END],
        opening={key(BANK, GBP): 500},
        extra=lambda day: {key(SNAP, FUND): 100},
    )

    gains = compute_gains(events, [(DAY, END)])

    assert gains.gains == []
    # The fund's rise of 100, less the 50 moved in.
    assert gains.reconciliation == Reconciliation(Decimal(0), Decimal(0), Decimal(50), Decimal(0))


def test_missing_price_counts():
    prices = Prices(
        GBP,
        {
            ACME: {BEFORE: Decimal(10), END: None},
            BTC: {BEFORE: Decimal(100), END: Decimal(110)},
        },
    )
    arrival = txn(DAY, P(WALLET, NEWCO, 3), P(UNASSIGNED, NEWCO, -3), prices=prices)  # no price
    events = book(
        [arrival], prices, [BEFORE, END], opening={key(BROKER, ACME): 5, key(WALLET, BTC): 1}
    )

    gains = compute_gains(events, [(DAY, END)])

    assert gains.missing_count == 2
    assert amounts(gains) == {key(WALLET, BTC): 10}
    assert gains.reconciliation == NO_PARTS  # NEWCO's arrival is left out with it


def test_trade_rounding_flow_is_not_a_gain():
    """A trade whose cash differs from quantity times price by a rounding the source posts on
    Unassigned: that rounding is a flow (no fee precedes it), so the legs do not cancel to
    zero but to it, and neither holding gains it a second time."""
    prices = Prices(GBP, {USD: Decimal("0.8"), ACME: Decimal("26.6664")})
    buy = txn(
        DAY,
        P(BROKER, ACME, 3, unit="33.333", unit_in=USD),
        P(BROKER, USD, "-100.00"),
        P(UNASSIGNED, USD, "0.001", flow=True),
        prices=prices,
    )
    events = book([buy], prices, [BEFORE, DAY], opening={key(BROKER, USD): 500})

    gains = compute_gains(events, [(DAY, DAY)])

    assert amounts(gains) == {}
    assert gains.reconciliation == NO_PARTS


def test_corporate_action_legs_count_on_their_own_days():
    """An action booked over two days: each leg counts in its own day's period, and one
    outside every period counts nowhere, while the event's legs are valued together."""
    second = DAY + timedelta(days=1)
    prices = Prices(GBP, {ACME: Decimal(30), NEWCO: Decimal(15)})
    action = txn(
        DAY,
        P(BROKER, ACME, -10),
        P(UNASSIGNED, ACME, 10),
        P(BROKER, NEWCO, 20, day=second),
        P(UNASSIGNED, NEWCO, -20, day=second),
        prices=prices,
        corporate_action="ibkr:broker:9",
    )
    events = book([action], prices, [BEFORE, DAY, second], opening={key(BROKER, ACME): 10})

    both = compute_gains(events, [(DAY, DAY), (second, second)])
    first_only = compute_gains(events, [(DAY, DAY)])

    assert both.gains == [] and both.reconciliation == NO_PARTS
    assert first_only.gains == []
    # The old shares left in range; the new arrive outside it.
    assert first_only.reconciliation.moved_in_kind == -300


def test_in_kind_moves_and_coin_fees():
    prices = Prices(GBP, {BTC: Decimal(100), USD: Decimal("0.8"), ACME: Decimal(50)})
    txns = [
        txn(DAY, P(WALLET, BTC, 2), P(UNASSIGNED, BTC, -2), prices=prices),  # arrival
        txn(DAY, P(WALLET, BTC, "-0.5"), P(HIDDEN, BTC, "0.5"), prices=prices),  # to hidden
        txn(DAY, P(BANK, GBP, 300), P(OPENING, GBP, -300), prices=prices),  # opening balance
        txn(
            DAY,
            P(WALLET, BTC, "-0.01", fee=True),
            P(UNASSIGNED, BTC, "0.01", mirror=True),
            prices=prices,
        ),
        # Shares moved in with a fee in cash: the shares are moved in kind, the fee a flow.
        txn(
            DAY,
            P(BROKER, ACME, 4),
            P(UNASSIGNED, ACME, -4),
            P(BROKER, USD, -5, fee=True),
            P(UNASSIGNED, USD, 5, flow=True, mirror=True),
            prices=prices,
        ),
    ]
    events = book(txns, prices, [BEFORE, DAY], opening={key(BROKER, USD): 10})

    gains = compute_gains(events, [(DAY, DAY)])

    assert gains.gains == []
    assert gains.reconciliation == Reconciliation(
        moved_in_kind=Decimal(200 - 50 + 300 + 200),
        non_trade_coin_fees=Decimal(-1),
        unexplained=Decimal(0),
        not_spending=Decimal(0),
    )


def test_one_way_transaction_is_no_swap():
    """Two instruments arriving together (or leaving together) swap nothing for nothing:
    each is moved in kind at market, and neither gains."""
    prices = Prices(GBP, {BTC: Decimal(100), ACME: Decimal(50)})
    arrive = txn(
        DAY,
        P(WALLET, BTC, 2),
        P(WALLET, ACME, 3),
        P(UNASSIGNED, BTC, -2),
        P(UNASSIGNED, ACME, -3),
        prices=prices,
    )
    leave = txn(
        END,
        P(WALLET, BTC, -1),
        P(WALLET, ACME, -1),
        P(HIDDEN, BTC, 1),
        P(HIDDEN, ACME, 1),
        prices=prices,
    )

    assert leg_values(arrive, GBP) == {0: 200, 1: 150, 2: -200, 3: -150}
    gains = compute_gains(book([arrive, leave], prices, [BEFORE, END]), [(DAY, END)])

    assert gains.gains == []
    assert gains.reconciliation.moved_in_kind == 350 - 150


def test_action_departing_without_price_shares_by_quantity():
    """A corporate action's arriving security at market; the departing ones, delisted and
    without a price, share its value by quantity."""
    prices = Prices(
        GBP,
        {
            ACME: {BEFORE: Decimal(24), DAY: None},
            FUND: {BEFORE: Decimal(10), DAY: None},
            NEWCO: Decimal(48),
        },
    )
    action = txn(
        DAY,
        P(BROKER, ACME, -30),
        P(BROKER, FUND, -10),
        P(BROKER, NEWCO, 40),
        P(UNASSIGNED, ACME, 30),
        P(UNASSIGNED, FUND, 10),
        P(UNASSIGNED, NEWCO, -40),
        prices=prices,
        corporate_action="trading212:9",
    )

    values = leg_values(action, GBP)

    assert [values[p] for p in range(3)] == [-1440, -480, 1920]
    events = book(
        [action], prices, [BEFORE, DAY], opening={key(BROKER, ACME): 30, key(BROKER, FUND): 10}
    )
    gains = compute_gains(events, [(DAY, DAY)])
    assert amounts(gains) == {key(BROKER, ACME): 1440 - 720, key(BROKER, FUND): 480 - 100}
    assert gains.missing_count == 0 and gains.reconciliation == NO_PARTS


# A generated ledger over three months, for the properties.
START, LAST = date(2026, 3, 1), date(2026, 5, 31)
EVE = START - timedelta(days=1)
MONTHS = [
    (date(2026, 3, 1), date(2026, 3, 31)),
    (date(2026, 4, 1), date(2026, 4, 30)),
    (date(2026, 5, 1), date(2026, 5, 31)),
]
EDGES = [EVE, *(end for _, end in MONTHS)]
SPAN = (LAST - START).days + 1
EVENTS = (
    "buy",
    "sell",
    "convert",
    "deposit",
    "spend",
    "usd_spend",
    "reward",
    "transfer",
    "via_transit",
    "arrival",
    "coin_fee",
    "hidden",
    "opening",
    "merger",
    "split",
    "hybrid_buy",
    "drift",
    "snapshot",
    "to_snapshots",
)
small = st.decimals(min_value=Decimal("0.0001"), max_value=Decimal(20), places=4)
cash = st.decimals(min_value=Decimal("0.01"), max_value=Decimal(2000), places=2)
unit_price = st.decimals(min_value=Decimal("0.5"), max_value=Decimal(500), places=4)


@dataclass(frozen=True)
class Spec:
    day: date
    postings: tuple[P, ...]
    income_kind: str | None = None
    corporate_action: str | None = None


@dataclass(frozen=True)
class Story:
    specs: tuple[Spec, ...]
    table: dict[UUID, Decimal | dict[date, Decimal | None]]
    drift: tuple[tuple[date, Decimal], ...]  # HYBRID's ACME snapshot drift legs, on the day
    snapshots: tuple[tuple[date, Decimal], ...]  # SNAP's FUND, from the day


@st.composite
def series(draw: st.DrawFn, values: st.SearchStrategy[Decimal]) -> dict[date, Decimal | None]:
    table: dict[date, Decimal | None] = {EVE: draw(values)}
    for offset, value in draw(st.lists(st.tuples(st.integers(0, SPAN - 1), values), max_size=5)):
        table[START + timedelta(days=offset)] = value
    return table


@st.composite
def stories(draw: st.DrawFn, *, fiat_at_one: bool = False, drift: bool = True) -> Story:
    table: dict[UUID, Decimal | dict[date, Decimal | None]] = {
        ACME: draw(series(unit_price)),
        NEWCO: draw(series(unit_price)),
        BTC: draw(series(unit_price)),
        FUND: draw(series(unit_price)),
    }
    if fiat_at_one:
        table[GBP] = table[USD] = Decimal(1)
    else:
        table[USD] = draw(series(rate))
    kinds = st.sampled_from([e for e in EVENTS if drift or e != "drift"])
    drawn = draw(
        st.lists(
            st.tuples(kinds, st.integers(0, SPAN - 1), small, cash, unit_price, st.booleans()),
            max_size=25,
        )
    )
    specs: list[Spec] = []
    drifts: list[tuple[date, Decimal]] = []
    snapshots: list[tuple[date, Decimal]] = [(EVE, Decimal(5))]
    for n, (kind, offset, q, a, unit, flag) in enumerate(drawn):
        day = START + timedelta(days=offset)
        next_day = day + timedelta(days=1)
        match kind:
            case "buy" | "sell" | "hybrid_buy":
                account = HYBRID if kind == "hybrid_buy" else BROKER
                sign = -1 if kind == "sell" else 1
                # The source's cash in cents, the rest posted on Unassigned (a rounding);
                # exact cash keeps every currency's numbers alike when rates are 1.
                paid = q * unit if fiat_at_one else (q * unit).quantize(CENT)
                postings = [
                    P(account, ACME, sign * q, unit=unit, unit_in=USD),
                    P(account, USD, -sign * paid),
                ]
                if flag:
                    postings += [P(account, USD, -a, fee=True), P(UNASSIGNED, USD, a, mirror=True)]
                if paid != q * unit:
                    # After a fee in its currency it is read as the fee's mirror: no flow.
                    rounding = sign * (paid - q * unit)
                    postings.append(P(UNASSIGNED, USD, rounding, flow=not flag, mirror=flag))
                specs.append(Spec(day, tuple(postings)))
            case "convert":
                got = a if fiat_at_one else a + unit
                specs.append(Spec(day, (P(BANK, GBP, -a), P(BANK, USD, got))))
            case "deposit":
                specs.append(Spec(day, (P(BANK, GBP, a), P(INCOME, GBP, -a, flow=True))))
            case "spend":
                specs.append(Spec(day, (P(BANK, GBP, -a), P(EXPENSE, GBP, a, flow=True))))
            case "usd_spend":
                specs.append(Spec(day, (P(BROKER, USD, -a), P(EXPENSE, USD, a, flow=True))))
            case "reward":
                postings = (P(WALLET, BTC, q), P(INCOME, BTC, -q, flow=True))
                specs.append(Spec(day, postings, income_kind="reward"))
            case "transfer":
                specs.append(Spec(day, (P(WALLET, BTC, -q), P(WALLET_B, BTC, q))))
            case "via_transit":
                specs.append(Spec(day, (P(WALLET, BTC, -q), P(IN_TRANSIT, BTC, q))))
                later = day + timedelta(days=3)
                specs.append(Spec(later, (P(IN_TRANSIT, BTC, -q), P(WALLET_B, BTC, q))))
            case "arrival":
                specs.append(Spec(day, (P(WALLET, BTC, q), P(UNASSIGNED, BTC, -q))))
            case "coin_fee":
                specs.append(
                    Spec(day, (P(WALLET, BTC, -q, fee=True), P(UNASSIGNED, BTC, q, mirror=True)))
                )
            case "hidden":
                specs.append(Spec(day, (P(WALLET, BTC, -q), P(HIDDEN, BTC, q))))
            case "opening":
                specs.append(Spec(day, (P(BANK, GBP, a), P(OPENING, GBP, -a))))
            case "merger":
                postings = (
                    P(BROKER, ACME, -q),
                    P(UNASSIGNED, ACME, q),
                    P(BROKER, NEWCO, q * 2, day=next_day),
                    P(UNASSIGNED, NEWCO, -q * 2, day=next_day),
                    P(BROKER, USD, a, day=next_day),
                    P(UNASSIGNED, USD, -a, day=next_day),
                )
                specs.append(Spec(day, postings, corporate_action=f"ibkr:broker:{n}"))
            case "split":
                postings = (P(BROKER, ACME, q), P(UNASSIGNED, ACME, -q))
                specs.append(Spec(day, postings, corporate_action=f"ibkr:broker:{n}"))
            case "drift":
                drifts.append((day, q if flag else -q))
            case "snapshot":
                snapshots.append((day, q * 10))
            case "to_snapshots":
                specs.append(Spec(day, (P(BANK, GBP, -a), P(SNAP, GBP, a))))
            case _:
                raise AssertionError(kind)
    specs.sort(key=lambda s: s.day)
    return Story(tuple(specs), table, tuple(drifts), tuple(sorted(snapshots)))


def materialise(story: Story, report: UUID) -> tuple[Events, Decimal]:
    """The story's events valued in the currency, and its flows' total as cashflow.flows
    counts them (each posting rounded once, negated)."""
    prices = Prices(report, story.table)
    txns = [
        txn(
            s.day,
            *s.postings,
            prices=prices,
            income_kind=s.income_kind,
            corporate_action=s.corporate_action,
        )
        for s in story.specs
    ] + [txn(day, P(HYBRID, ACME, q, drift=True), prices=prices) for day, q in story.drift]
    flows = Decimal(0)
    for s in story.specs:
        for p in s.postings:
            day = p.day or s.day
            if p.flow and START <= day <= LAST:
                unit = prices.on(p.instrument, day)
                assert unit is not None
                flows -= r12(Decimal(str(p.quantity)) * unit)

    def extra(day: date) -> dict[HoldingKey, Decimal]:
        fund = [q for d, q in story.snapshots if d <= day][-1]
        return {key(SNAP, FUND): fund}

    return book(txns, prices, EDGES, opening={key(BANK, GBP): 1000}, extra=extra), flows


def _value(events: Events, day: date) -> Decimal:
    return sum((r12(b.value or Decimal(0)) for b in events.boundaries[day].values()), Decimal(0))


@settings(max_examples=200)
@given(story=stories())
def test_periods_add_up(story: Story):
    events, _ = materialise(story, GBP)

    monthly = compute_gains(events, MONTHS)
    whole = compute_gains(events, [(START, LAST)])

    by_month, by_range = amounts(monthly), amounts(whole)
    assert fees(monthly) == fees(whole)
    assert monthly.missing_count == whole.missing_count == 0
    assert all(g.amount == r12(g.amount) for g in monthly.gains)
    # The gains alone add up, a hybrid account's drift on: it is valued on its own day.
    assert by_month == by_range
    assert monthly.reconciliation == whole.reconciliation


@settings(max_examples=200)
@given(story=stories(fiat_at_one=True))
def test_currency_rate_one_invariant(story: Story):
    in_gbp, _ = materialise(story, GBP)
    in_usd, _ = materialise(story, USD)

    assert compute_gains(in_gbp, MONTHS) == compute_gains(in_usd, MONTHS)


@settings(max_examples=200)
@given(story=stories())
def test_reconciles_with_value_change(story: Story):
    """§4.6 without the database: the holdings' change of value is the flows plus the gains
    plus each reconciliation part, exactly."""
    events, flows = materialise(story, GBP)

    gains = compute_gains(events, MONTHS)

    parts = gains.reconciliation
    change = _value(events, LAST) - _value(events, EVE)
    total = sum((g.amount for g in gains.gains), Decimal(0))
    assert gains.missing_count == 0
    assert change == (
        total + flows + parts.moved_in_kind + parts.non_trade_coin_fees + parts.unexplained
    )
