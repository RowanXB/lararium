"""The average-cost pools and the sales list (investment returns design §4.5), without a
database: the transactions are built here, as the gains tests build them. Amounts, names and
dates are invented."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from hypothesis import given, settings
from hypothesis import strategies as st

from lararium.modules.finance.cost_pools import Pool, Sale, replay
from lararium.modules.finance.holding_events import Txn
from tests.finance.test_gains import (
    ACME,
    BNB,
    BROKER,
    BTC,
    DAY,
    EXCHANGE,
    GBP,
    HIDDEN,
    HYBRID,
    IN_TRANSIT,
    INCOME,
    NEWCO,
    OPENING,
    UNASSIGNED,
    USD,
    USDT,
    WALLET,
    WALLET_B,
    P,
    Prices,
    key,
    r12,
    txn,
)

LATER = DAY + timedelta(days=5)
ZERO = Decimal(0)


def buy(day: date, quantity: Decimal | str | int, unit: Decimal | str | int, prices: Prices) -> Txn:
    """ACME bought at the broker for GBP, with no fee."""
    q, u = Decimal(str(quantity)), Decimal(str(unit))
    return txn(day, P(BROKER, ACME, q, unit=u, unit_in=GBP), P(BROKER, GBP, -q * u), prices=prices)


def sell(
    day: date, quantity: Decimal | str | int, unit: Decimal | str | int, prices: Prices
) -> Txn:
    """ACME sold at the broker for GBP, with no fee."""
    q, u = Decimal(str(quantity)), Decimal(str(unit))
    return txn(day, P(BROKER, ACME, -q, unit=u, unit_in=GBP), P(BROKER, GBP, q * u), prices=prices)


def opening(account, instrument, quantity: Decimal | str | int, prices: Prices) -> Txn:
    q = Decimal(str(quantity))
    return txn(DAY, P(account, instrument, q), P(OPENING, instrument, -q), prices=prices)


def test_buy_sell_realised():
    prices = Prices(GBP, {ACME: Decimal(110)})
    bought = txn(
        DAY,
        P(BROKER, ACME, 10, unit=100, unit_in=GBP),
        P(BROKER, GBP, -1000),
        P(BROKER, GBP, -1, fee=True),
        P(UNASSIGNED, GBP, 1, mirror=True),
        prices=prices,
    )
    sold = txn(
        LATER,
        P(BROKER, ACME, -4, unit=120, unit_in=GBP),
        P(BROKER, GBP, 480),
        P(BROKER, GBP, -1, fee=True),
        P(UNASSIGNED, GBP, 1, mirror=True),
        prices=prices,
    )

    pools, sales = replay([bought, sold], GBP)

    average = Decimal("100.1")
    assert sales == [
        Sale(
            transaction_id=sold.id,
            booking_date=LATER,
            key=key(BROKER, ACME),
            quantity=Decimal(4),
            proceeds=Decimal(480),
            cost=4 * average,
            realised=480 - 1 - 4 * average,
            fees=Decimal(1),
            unknown_share=ZERO,
        )
    ]
    assert pools[key(BROKER, ACME)] == Pool(Decimal(6), ZERO, 6 * average)
    assert key(BROKER, GBP) not in pools  # money has no pool


def test_replay_follows_booking_order():
    prices = Prices(GBP, {})
    first, second = buy(DAY, 10, 100, prices), sell(LATER, 4, 120, prices)

    assert replay([second, first], GBP) == replay([first, second], GBP)


shares = st.decimals(min_value=Decimal("0.0001"), max_value=Decimal(1000), places=4)
money = st.decimals(min_value=Decimal("0.01"), max_value=Decimal(10000), places=2)


@settings(max_examples=200)
@given(
    bought=shares,
    known_unit=money,
    unknown=st.one_of(st.just(ZERO), shares),
    factor=st.sampled_from([2, 4, 5, 8, 10]),
    reverse=st.booleans(),
)
def test_split_keeps_cost(
    bought: Decimal, known_unit: Decimal, unknown: Decimal, factor: int, reverse: bool
):
    prices = Prices(GBP, {ACME: Decimal(50)})
    txns = [buy(DAY, bought, known_unit, prices)]
    if unknown:
        txns.append(opening(BROKER, ACME, unknown, prices))
    held = bought + unknown
    after = held / factor if reverse else held * factor
    change = after - held
    txns.append(
        txn(
            LATER,
            P(BROKER, ACME, change),
            P(UNASSIGNED, ACME, -change),
            prices=prices,
            corporate_action="ibkr:broker:1",
        )
    )

    pools, sales = replay(txns, GBP)

    pool = pools[key(BROKER, ACME)]
    assert sales == []
    assert pool.cost == r12(bought * known_unit)
    assert pool.quantity == after
    assert pool.unknown_quantity == (unknown / factor if reverse else unknown * factor)


@settings(max_examples=200)
@given(
    bought=shares,
    unit=money,
    unknown=st.one_of(st.just(ZERO), shares),
    moved=st.decimals(min_value=Decimal("0.01"), max_value=Decimal(1), places=2),
    via_transit=st.booleans(),
    price=money,
)
def test_transfer_carries_cost(
    bought: Decimal,
    unit: Decimal,
    unknown: Decimal,
    moved: Decimal,
    via_transit: bool,
    price: Decimal,
):
    """However the price moves meanwhile, the average cost moves with the quantity, and the
    unknown quantity in proportion; nothing is realised."""
    prices = Prices(GBP, {BTC: {DAY: price, LATER: price * 2}})
    txns = [
        txn(
            DAY,
            P(WALLET, BTC, bought, unit=unit, unit_in=GBP),
            P(WALLET, GBP, -bought * unit),
            prices=prices,
        )
    ]
    if unknown:
        txns.append(opening(WALLET, BTC, unknown, prices))
    held = bought + unknown
    quantity = held * moved
    if via_transit:
        txns += [
            txn(DAY, P(WALLET, BTC, -quantity), P(IN_TRANSIT, BTC, quantity), prices=prices),
            txn(LATER, P(IN_TRANSIT, BTC, -quantity), P(WALLET_B, BTC, quantity), prices=prices),
        ]
    else:
        txns.append(
            txn(LATER, P(WALLET, BTC, -quantity), P(WALLET_B, BTC, quantity), prices=prices)
        )

    pools, sales = replay(txns, GBP)

    cost = r12(bought * unit)
    source, arrived = pools[key(WALLET, BTC)], pools[key(WALLET_B, BTC)]
    assert sales == []
    assert arrived.quantity == quantity and source.quantity == held - quantity
    assert source.cost + arrived.cost == cost
    assert abs(arrived.cost - cost * moved) <= Decimal("1e-12")
    assert abs(arrived.unknown_quantity - unknown * moved) <= Decimal("1e-18")
    assert source.unknown_quantity + arrived.unknown_quantity == unknown
    if via_transit:
        assert pools[key(IN_TRANSIT, BTC)] == Pool(ZERO, ZERO, ZERO)


def test_reward_cost_is_income_value():
    prices = Prices(GBP, {BTC: Decimal("41234.56")})
    reward = txn(
        DAY,
        P(WALLET, BTC, "0.00123"),
        P(INCOME, BTC, "-0.00123", flow=True),
        prices=prices,
        income_kind="reward",
    )

    pools, sales = replay([reward], GBP)

    assert pools[key(WALLET, BTC)] == Pool(
        Decimal("0.00123"), ZERO, Decimal("0.00123") * Decimal("41234.56")
    )
    assert sales == []


def test_opening_balance_unknown_cost():
    prices = Prices(GBP, {ACME: Decimal(12), BTC: Decimal(100)})
    txns = [
        opening(BROKER, ACME, 5, prices),
        buy(LATER, 5, 10, prices),
        # Arrived in kind, not from an own account: unknown cost too.
        txn(DAY, P(WALLET, BTC, 2), P(UNASSIGNED, BTC, -2), prices=prices),
    ]

    pools, sales = replay(txns, GBP)

    assert pools[key(BROKER, ACME)] == Pool(Decimal(10), Decimal(5), Decimal(50))
    assert pools[key(WALLET, BTC)] == Pool(Decimal(2), Decimal(2), ZERO)
    assert sales == []


def test_unknown_taken_in_proportion():
    prices = Prices(GBP, {ACME: Decimal(15)})
    sold = sell(LATER, 4, 20, prices)
    left = txn(LATER, P(BROKER, ACME, -2), P(HIDDEN, ACME, 2), prices=prices)  # to hidden
    txns = [opening(BROKER, ACME, 5, prices), buy(DAY, 5, 10, prices), sold, left]

    pools, sales = replay(txns, GBP)

    # Half of the 4 sold had no known cost: the realised figure is the known half's.
    assert sales == [
        Sale(
            transaction_id=sold.id,
            booking_date=LATER,
            key=key(BROKER, ACME),
            quantity=Decimal(4),
            proceeds=Decimal(80),
            cost=Decimal(20),
            realised=Decimal(40 - 20),
            fees=ZERO,
            unknown_share=Decimal("0.5"),
        )
    ]
    # The departure in kind takes average cost and half unknown, and realises nothing.
    assert pools[key(BROKER, ACME)] == Pool(Decimal(4), Decimal(2), Decimal(20))


def test_missing_value_is_unknown_cost():
    """A buy whose unit currency has no rate that day: its quantity's cost is unknown."""
    prices = Prices(GBP, {USD: None, ACME: Decimal(10)})
    bought = txn(DAY, P(BROKER, ACME, 3, unit=10, unit_in=USD), P(BROKER, USD, -30), prices=prices)

    pools, _ = replay([buy(DAY, 2, 8, prices), bought], GBP)

    assert pools[key(BROKER, ACME)] == Pool(Decimal(5), Decimal(3), Decimal(16))


def test_short_then_cover():
    prices = Prices(GBP, {ACME: Decimal(90)})
    short = sell(DAY, 5, 100, prices)
    cover = buy(LATER, 3, 80, prices)
    past = buy(LATER, 4, 90, prices)

    pools, sales = replay([short, cover, past], GBP)

    assert [(s.transaction_id, s.quantity, s.proceeds, s.cost, s.realised) for s in sales] == [
        (cover.id, 3, 300, 240, 60),
        (past.id, 2, 200, 180, 20),
    ]
    assert pools[key(BROKER, ACME)] == Pool(Decimal(2), ZERO, Decimal(180))

    # A sale past a long position: the long part is realised, the rest opens a short.
    pools, sales = replay([buy(DAY, 2, 20, prices), sell(LATER, 5, 30, prices)], GBP)

    assert [(s.quantity, s.proceeds, s.cost, s.realised) for s in sales] == [(2, 60, 40, 20)]
    assert pools[key(BROKER, ACME)] == Pool(Decimal(-3), ZERO, Decimal(-90))


def test_given_up_coin_is_sale():
    unit = Decimal("66666.66666667")  # 200 USDT for 0.003 BTC, rounded as a convert posts it
    prices = Prices(GBP, {USDT: Decimal("0.8"), BTC: Decimal("53333.33"), BNB: Decimal(480)})
    bought = txn(
        DAY,
        P(EXCHANGE, USDT, 200, unit="0.75", unit_in=GBP),
        P(EXCHANGE, GBP, -150),
        prices=prices,
    )
    reward = txn(
        DAY,
        P(EXCHANGE, BNB, 1),
        P(INCOME, BNB, -1, flow=True),
        prices=Prices(GBP, {BNB: Decimal(400)}),
        income_kind="reward",
    )
    convert = txn(
        LATER,
        P(EXCHANGE, USDT, -200),
        P(EXCHANGE, BTC, "0.003", unit=unit, unit_in=USDT),
        P(EXCHANGE, BNB, "-0.002", fee=True),
        P(UNASSIGNED, BNB, "0.002", mirror=True),
        prices=prices,
    )

    pools, sales = replay([bought, reward, convert], GBP)

    value = Decimal("0.003") * unit * Decimal("0.8")  # what the BTC cost, in GBP
    assert value == Decimal("160.000000000008")
    assert sales == [
        Sale(
            convert.id,
            LATER,
            key(EXCHANGE, USDT),
            Decimal(200),
            value,
            Decimal(150),
            value - 150,
            ZERO,
            ZERO,
        ),
        Sale(
            convert.id,
            LATER,
            key(EXCHANGE, BNB),
            Decimal("0.002"),
            Decimal("0.96"),
            Decimal("0.8"),
            Decimal("0.16"),
            ZERO,
            ZERO,
        ),
    ]
    # The BTC's cost is the quote coin's value plus the BNB fee.
    assert pools[key(EXCHANGE, BTC)] == Pool(Decimal("0.003"), ZERO, value + Decimal("0.96"))
    assert pools[key(EXCHANGE, USDT)] == Pool(ZERO, ZERO, ZERO)
    assert pools[key(EXCHANGE, BNB)] == Pool(Decimal("0.998"), ZERO, Decimal("399.2"))


def test_merger_moves_cost():
    """ACME (cost 2000) becomes NEWCO worth 1800 and USD 750 worth 600, booked over two
    days: one step. Three quarters of the cost moves to NEWCO; the cash quarter is a sale."""
    second = LATER + timedelta(days=1)
    prices = Prices(GBP, {USD: Decimal("0.8"), ACME: Decimal(24), NEWCO: Decimal(45)})
    merger = txn(
        LATER,
        P(BROKER, ACME, -100),
        P(UNASSIGNED, ACME, 100),
        P(BROKER, NEWCO, 40, day=second),
        P(UNASSIGNED, NEWCO, -40, day=second),
        P(BROKER, USD, 750, day=second),
        P(UNASSIGNED, USD, -750, day=second),
        prices=prices,
        corporate_action="ibkr:broker:7",
    )

    pools, sales = replay([buy(DAY, 100, 20, prices), merger], GBP)

    assert sales == [
        Sale(
            transaction_id=merger.id,
            booking_date=second,
            key=key(BROKER, ACME),
            quantity=Decimal(25),
            proceeds=Decimal(600),
            cost=Decimal(500),
            realised=Decimal(100),
            fees=ZERO,
            unknown_share=ZERO,
        )
    ]
    assert pools[key(BROKER, ACME)] == Pool(ZERO, ZERO, ZERO)
    assert pools[key(BROKER, NEWCO)] == Pool(Decimal(40), ZERO, Decimal(1500))


def test_coin_spent_on_non_trade_fee():
    """A wallet transfer whose network fee is paid in the coin: no trade, so the fee takes
    average cost out of the pool and lists no sale."""
    prices = Prices(GBP, {BTC: Decimal(1200)})
    bought = txn(
        DAY, P(WALLET, BTC, 1, unit=1000, unit_in=GBP), P(WALLET, GBP, -1000), prices=prices
    )
    sent = txn(
        LATER,
        P(WALLET, BTC, "-0.4"),
        P(WALLET_B, BTC, "0.4"),
        P(WALLET, BTC, "-0.01", fee=True),
        P(UNASSIGNED, BTC, "0.01", mirror=True),
        prices=prices,
    )

    pools, sales = replay([bought, sent], GBP)

    assert sales == []
    assert pools[key(WALLET, BTC)] == Pool(Decimal("0.59"), ZERO, Decimal(590))
    assert pools[key(WALLET_B, BTC)] == Pool(Decimal("0.4"), ZERO, Decimal(400))


def _fill(day: date, *postings: P, prices: Prices, fill: str) -> Txn:
    """A Trading 212 corporate-action fill: one instrument, never merged with another."""
    return txn(day, *postings, prices=prices, corporate_action=f"trading212:{fill}")


def test_trading212_acquisition_fills():
    """Trading 212 posts an acquisition's old and new shares as separate fills, which nothing
    links: the old fill's cost leaves the emptied pool (a sale if cash comes with it), and the
    new shares arrive of unknown cost."""
    prices = Prices(GBP, {USD: Decimal("0.8"), ACME: Decimal(24), NEWCO: Decimal(45)})
    second = LATER + timedelta(days=1)
    new_shares = _fill(
        second, P(BROKER, NEWCO, 40), P(UNASSIGNED, NEWCO, -40), prices=prices, fill="new"
    )

    # STOCK_ACQUISITION: the old shares leave alone.
    old = _fill(LATER, P(BROKER, ACME, -100), P(UNASSIGNED, ACME, 100), prices=prices, fill="a")
    pools, sales = replay([buy(DAY, 100, 20, prices), old, new_shares], GBP)

    assert sales == []
    assert pools[key(BROKER, ACME)] == Pool(ZERO, ZERO, ZERO)
    assert pools[key(BROKER, NEWCO)] == Pool(Decimal(40), Decimal(40), ZERO)

    # CASH_AND_STOCK_ACQUISITION: the cash comes on the old fill, which is then a sale.
    old_with_cash = _fill(
        LATER,
        P(BROKER, ACME, -100),
        P(UNASSIGNED, ACME, 100),
        P(BROKER, USD, 750),
        P(UNASSIGNED, USD, -750),
        prices=prices,
        fill="b",
    )
    pools, sales = replay([buy(DAY, 100, 20, prices), old_with_cash, new_shares], GBP)

    assert [(s.key, s.quantity, s.proceeds, s.cost, s.realised) for s in sales] == [
        (key(BROKER, ACME), 100, 600, 2000, -1400)
    ]
    assert pools[key(BROKER, ACME)] == Pool(ZERO, ZERO, ZERO)
    assert pools[key(BROKER, NEWCO)] == Pool(Decimal(40), Decimal(40), ZERO)

    # The cash on the new fill instead: nothing departs to give a cost, so it is unknown.
    new_with_cash = _fill(
        second,
        P(BROKER, NEWCO, 40),
        P(UNASSIGNED, NEWCO, -40),
        P(BROKER, USD, 750),
        P(UNASSIGNED, USD, -750),
        prices=prices,
        fill="c",
    )
    pools, sales = replay([buy(DAY, 100, 20, prices), old, new_with_cash], GBP)

    assert sales == []
    assert pools[key(BROKER, ACME)] == Pool(ZERO, ZERO, ZERO)
    assert pools[key(BROKER, NEWCO)] == Pool(Decimal(40), Decimal(40), ZERO)


@st.composite
def histories(draw: st.DrawFn) -> list[Txn]:
    """A broker's ACME and a wallet's BTC: buys, sales and departures never past what is
    held, opening balances, rewards, splits and transfers between the two wallets."""
    prices = Prices(GBP, {ACME: Decimal(30), BTC: Decimal(500)})
    held = {BROKER: Decimal(0), WALLET: Decimal(0), WALLET_B: Decimal(0)}
    txns: list[Txn] = []
    for n in range(draw(st.integers(min_value=1, max_value=12))):
        day = DAY + timedelta(days=n)
        account = draw(st.sampled_from([BROKER, WALLET, WALLET_B]))
        coin = ACME if account == BROKER else BTC
        q = draw(shares)
        fraction = draw(st.decimals(min_value=Decimal("0.01"), max_value=Decimal(1), places=2))
        part = held[account] * fraction
        event = draw(
            st.sampled_from(
                ["buy", "sell", "open", "reward", "out", "split", "vanish", "issue", "move"]
            )
        )
        if event == "buy":
            unit = draw(money)
            txns.append(
                txn(
                    day,
                    P(account, coin, q, unit=unit, unit_in=GBP),
                    P(account, GBP, -q * unit),
                    prices=prices,
                )
            )
            held[account] += q
        elif event == "sell" and part:
            unit = draw(money)
            txns.append(
                txn(
                    day,
                    P(account, coin, -part, unit=unit, unit_in=GBP),
                    P(account, GBP, part * unit),
                    prices=prices,
                )
            )
            held[account] -= part
        elif event == "open":
            txns.append(txn(day, P(account, coin, q), P(OPENING, coin, -q), prices=prices))
            held[account] += q
        elif event == "reward":
            txns.append(
                txn(
                    day,
                    P(account, coin, q),
                    P(INCOME, coin, -q, flow=True),
                    prices=prices,
                    income_kind="reward",
                )
            )
            held[account] += q
        elif event == "out" and part:
            txns.append(txn(day, P(account, coin, -part), P(HIDDEN, coin, part), prices=prices))
            held[account] -= part
        elif event == "split" and held[account]:
            change = held[account] * (draw(st.integers(min_value=2, max_value=5)) - 1)
            txns.append(
                txn(
                    day,
                    P(account, coin, change),
                    P(UNASSIGNED, coin, -change),
                    prices=prices,
                    corporate_action=f"ibkr:x:{n}",
                )
            )
            held[account] += change
        elif event == "vanish" and held[account]:
            # A corporate action on one instrument taking the pool to zero (the old shares of
            # a Trading 212 acquisition), or putting shares into an empty pool (its new ones).
            change = -held[account]
            txns.append(
                txn(
                    day,
                    P(account, coin, change),
                    P(UNASSIGNED, coin, -change),
                    prices=prices,
                    corporate_action=f"trading212:{n}",
                )
            )
            held[account] = Decimal(0)
        elif event == "issue" and not held[account]:
            txns.append(
                txn(
                    day,
                    P(account, coin, q),
                    P(UNASSIGNED, coin, -q),
                    prices=prices,
                    corporate_action=f"trading212:{n}",
                )
            )
            held[account] = q
        elif event == "move" and account != BROKER and part:
            other = WALLET_B if account == WALLET else WALLET
            txns.append(txn(day, P(account, BTC, -part), P(other, BTC, part), prices=prices))
            held[account] -= part
            held[other] += part
    return txns


@settings(max_examples=200)
@given(history=histories())
def test_pool_never_negative_cost_on_long(history: list[Txn]):
    for end in range(1, len(history) + 1):
        pools, sales = replay(history[:end], GBP)
        for pool in pools.values():
            assert pool.quantity >= 0
            assert pool.cost >= 0
            assert 0 <= pool.unknown_quantity <= pool.quantity
            if pool.quantity == pool.unknown_quantity:
                assert pool.cost == 0
        for sale in sales:
            assert sale.quantity > 0
            assert 0 <= sale.unknown_share <= 1
            assert sale.cost is not None and sale.cost >= 0


def test_drift_adds_unknown_and_removes_at_average():
    """A hybrid account's snapshot drift, in booking order: what it adds is of unknown cost,
    what it removes takes average cost from both parts in proportion, with no sale; a sale
    after it sells the unknown part in proportion."""
    prices = Prices(GBP, {ACME: Decimal(100)})
    bought = txn(
        DAY,
        P(HYBRID, ACME, 1, unit=100, unit_in=GBP),
        P(HYBRID, GBP, -100),
        prices=prices,
    )
    added = txn(DAY + timedelta(days=1), P(HYBRID, ACME, "0.5", drift=True), prices=prices)
    sold = txn(
        LATER,
        P(HYBRID, ACME, "-1.5", unit=120, unit_in=GBP),
        P(HYBRID, GBP, 180),
        prices=prices,
    )

    pools, sales = replay([sold, added, bought], GBP)
    assert pools[key(HYBRID, ACME)] == Pool(ZERO, ZERO, ZERO)
    [sale] = sales
    assert (sale.quantity, sale.proceeds, sale.cost) == (Decimal("1.5"), Decimal(180), 100)
    assert sale.unknown_share == r12(Decimal(1) / 3)
    assert sale.realised == Decimal(20)  # two thirds of 180, less 100

    removed = txn(DAY + timedelta(days=1), P(HYBRID, ACME, "-0.75", drift=True), prices=prices)
    pools, sales = replay([bought, added, removed], GBP)
    # 1.5 held, a third unknown; half of it goes, half of each part.
    assert pools[key(HYBRID, ACME)] == Pool(Decimal("0.75"), Decimal("0.25"), Decimal(50))
    assert sales == []


def absorbed(posted: Txn, snapshot: Txn) -> Txn:
    """A transaction booked after the snapshot that occurred by its moment, which is what
    lets the snapshot count it (holding_events)."""
    return replace(posted, occurred_at=snapshot.occurred_at - timedelta(hours=1))


def test_drift_of_an_absorbed_buy():
    """A snapshot that counted a buy before the buy was booked has a drift leg on its own
    day and the opposite leg on the buy's booking day. The early count arrives of unknown
    cost and leaves, unknown first, after the buy: 10 held at a cost of 100 and 5 bought at
    10 are 15 of known cost 150, none of it unknown."""
    prices = Prices(GBP, {ACME: Decimal(10)})
    snapped, booked = DAY + timedelta(days=9), DAY + timedelta(days=11)
    drift = txn(
        snapped,
        P(HYBRID, ACME, 5, drift=True),
        P(HYBRID, ACME, -5, day=booked, drift=True),
        prices=prices,
    )
    bought = absorbed(
        txn(booked, P(HYBRID, ACME, 5, unit=10, unit_in=GBP), P(HYBRID, GBP, -50), prices=prices),
        drift,
    )
    opened = txn(
        DAY, P(HYBRID, ACME, 10, unit=10, unit_in=GBP), P(HYBRID, GBP, -100), prices=prices
    )

    pools, sales = replay([opened, drift, bought], GBP)
    assert pools[key(HYBRID, ACME)] == Pool(Decimal(15), ZERO, Decimal(150))
    assert sales == []
    assert [leg.day for leg in drift.legs] == [snapped, booked]


def test_drift_of_an_absorbed_buy_before_a_sale():
    """A sale between the snapshot and the absorbed buy's booking day sees what the snapshot
    showed: 15 held, 12 sold as one sale, no short. 10 held at 10 each; the snapshot shows
    15, a third of it of unknown cost; 12 sold at 10 take 8 known (80) and 4 unknown; the
    buy of 5 at 10 then replaces the unknown 1 left, so 3 remain at 30."""
    prices = Prices(GBP, {ACME: Decimal(10)})
    snapped, sold_on, booked = (DAY + timedelta(days=n) for n in (9, 10, 11))
    opened = txn(
        DAY, P(HYBRID, ACME, 10, unit=10, unit_in=GBP), P(HYBRID, GBP, -100), prices=prices
    )
    drift = txn(
        snapped,
        P(HYBRID, ACME, 5, drift=True),
        P(HYBRID, ACME, -5, day=booked, drift=True),
        prices=prices,
    )
    sold = txn(
        sold_on, P(HYBRID, ACME, -12, unit=10, unit_in=GBP), P(HYBRID, GBP, 120), prices=prices
    )
    bought = absorbed(
        txn(booked, P(HYBRID, ACME, 5, unit=10, unit_in=GBP), P(HYBRID, GBP, -50), prices=prices),
        drift,
    )

    pools, sales = replay([opened, drift, sold, bought], GBP)
    assert sales == [
        Sale(
            transaction_id=sold.id,
            booking_date=sold_on,
            key=key(HYBRID, ACME),
            quantity=Decimal(12),
            proceeds=Decimal(120),
            cost=Decimal(80),
            realised=ZERO,
            fees=ZERO,
            unknown_share=r12(Decimal(1) / 3),
        )
    ]
    assert pools[key(HYBRID, ACME)] == Pool(Decimal(3), ZERO, Decimal(30))

    # Ending before the buy is booked leaves the sale as it was; the snapshot still has its
    # leg on the buy's day (holding_events), which is not replayed.
    pools, early = replay([opened, drift, sold], GBP, sold_on)
    assert early == sales
    assert pools[key(HYBRID, ACME)] == Pool(Decimal(3), Decimal(1), Decimal(20))

    # A buy at the snapshot's very moment is one it counted: whatever the ids, the count
    # leaves after the buy, so no short opens and nothing is covered.
    at_moment = replace(bought, occurred_at=drift.occurred_at)
    for buy_id in (UUID(int=0), UUID(int=2**128 - 1)):
        _, tied = replay([opened, drift, sold, replace(at_moment, id=buy_id)], GBP)
        assert [(s.transaction_id, s.quantity) for s in tied] == [(sold.id, Decimal(12))]


def test_snapshot_comes_after_a_trade_at_its_moment():
    """A snapshot counts what occurred by its moment, a trade at that very moment too, so
    the trade comes first whatever the ids: 10 held at 10 each, 8 sold at the snapshot's
    moment cost 80; the snapshot's 5 more arrive after, of unknown cost."""
    prices = Prices(GBP, {ACME: Decimal(10)})
    snapped = DAY + timedelta(days=9)
    opened = txn(
        DAY, P(HYBRID, ACME, 10, unit=10, unit_in=GBP), P(HYBRID, GBP, -100), prices=prices
    )
    drift = txn(snapped, P(HYBRID, ACME, 5, drift=True), prices=prices)
    sold = txn(
        snapped, P(HYBRID, ACME, -8, unit=10, unit_in=GBP), P(HYBRID, GBP, 80), prices=prices
    )
    assert sold.occurred_at == drift.occurred_at
    for sold_id in (UUID(int=0), UUID(int=2**128 - 1)):
        pools, sales = replay([opened, drift, replace(sold, id=sold_id)], GBP)
        assert [(s.cost, s.unknown_share) for s in sales] == [(Decimal(80), ZERO)]
        assert pools[key(HYBRID, ACME)] == Pool(Decimal(7), Decimal(5), Decimal(20))


def test_split_of_a_snapshot_day_does_not_depend_on_the_end():
    """A snapshot that lost 5 and counted a buy of 5 booked later has no drift on its own
    day, only the leg taking the buy back. A sale between sees the same pool whether the
    range ends before the buy's day or after it."""
    prices = Prices(GBP, {ACME: Decimal(10)})
    snapped, sold_on, booked = (DAY + timedelta(days=n) for n in (9, 10, 11))
    opened = txn(
        DAY, P(HYBRID, ACME, 10, unit=10, unit_in=GBP), P(HYBRID, GBP, -100), prices=prices
    )
    drift = txn(snapped, P(HYBRID, ACME, -5, day=booked, drift=True), prices=prices)
    sold = txn(
        sold_on, P(HYBRID, ACME, -5, unit=12, unit_in=GBP), P(HYBRID, GBP, 60), prices=prices
    )
    bought = absorbed(
        txn(booked, P(HYBRID, ACME, 5, unit=10, unit_in=GBP), P(HYBRID, GBP, -50), prices=prices),
        drift,
    )

    _, whole = replay([opened, drift, sold, bought], GBP)
    _, early = replay([opened, drift, sold], GBP, sold_on)
    assert early == whole


def test_drift_of_an_absorbed_sale():
    """A snapshot that counted a sale before the sale was booked leaves the pool as it is:
    the sale sells 12 of 15 at a cost of 120; a pool before the sale is booked leaves the 12
    out at average cost, as the snapshot shows the holding."""
    prices = Prices(GBP, {ACME: Decimal(12)})
    snapped, booked = DAY + timedelta(days=9), DAY + timedelta(days=11)
    opened = txn(
        DAY, P(HYBRID, ACME, 15, unit=10, unit_in=GBP), P(HYBRID, GBP, -150), prices=prices
    )
    drift = txn(
        snapped,
        P(HYBRID, ACME, -12, drift=True),
        P(HYBRID, ACME, 12, day=booked, drift=True),
        prices=prices,
    )
    sold = absorbed(
        txn(booked, P(HYBRID, ACME, -12, unit=12, unit_in=GBP), P(HYBRID, GBP, 144), prices=prices),
        drift,
    )

    pools, sales = replay([opened, drift, sold], GBP)
    assert sales == [
        Sale(
            transaction_id=sold.id,
            booking_date=booked,
            key=key(HYBRID, ACME),
            quantity=Decimal(12),
            proceeds=Decimal(144),
            cost=Decimal(120),
            realised=Decimal(24),
            fees=ZERO,
            unknown_share=ZERO,
        )
    ]
    assert pools[key(HYBRID, ACME)] == Pool(Decimal(3), ZERO, Decimal(30))
    pools, _ = replay([opened, drift, sold], GBP, snapped)
    assert pools[key(HYBRID, ACME)] == Pool(Decimal(3), ZERO, Decimal(30))


def test_sale_counted_early_leaves_the_average_of_trades_in_between():
    """10 held at 100, a sale of 5 a snapshot counted two days before it is booked, and a buy
    of 5 at 30 and a sale of 5 in between: each sale costs what it would with no snapshot,
    since taking the 5 out early would change the average the sale in between takes (review
    of PR 59, round 4)."""
    prices = Prices(GBP, {ACME: Decimal(20)})
    snapped, between, booked = (DAY + timedelta(days=n) for n in (1, 2, 3))
    opened = txn(
        DAY, P(HYBRID, ACME, 10, unit=10, unit_in=GBP), P(HYBRID, GBP, -100), prices=prices
    )
    drift = txn(
        snapped,
        P(HYBRID, ACME, -5, drift=True),
        P(HYBRID, ACME, 5, day=booked, drift=True),
        prices=prices,
    )
    trades = [
        txn(between, P(HYBRID, ACME, 5, unit=30, unit_in=GBP), P(HYBRID, GBP, -150), prices=prices),
        txn(between, P(HYBRID, ACME, -5, unit=20, unit_in=GBP), P(HYBRID, GBP, 100), prices=prices),
        absorbed(
            txn(
                booked,
                P(HYBRID, ACME, -5, unit=20, unit_in=GBP),
                P(HYBRID, GBP, 100),
                prices=prices,
            ),
            drift,
        ),
    ]

    with_snapshot = replay([opened, drift, *trades], GBP)
    assert with_snapshot == replay([opened, *trades], GBP)
    assert [round(sale.cost or ZERO, 2) for sale in with_snapshot[1]] == [Decimal("83.33")] * 2


def test_drift_of_an_absorbed_buy_then_a_sale_that_day():
    """A sale later on the absorbed buy's booking day comes after the count is taken back, so
    it sells known cost: 10 held at 10 each and 5 bought at 10 are 15 at 150; 7 sold at 12
    cost 70 and realise 14."""
    prices = Prices(GBP, {ACME: Decimal(10)})
    snapped, booked = DAY + timedelta(days=9), DAY + timedelta(days=11)
    opened = txn(
        DAY, P(HYBRID, ACME, 10, unit=10, unit_in=GBP), P(HYBRID, GBP, -100), prices=prices
    )
    drift = txn(
        snapped,
        P(HYBRID, ACME, 5, drift=True),
        P(HYBRID, ACME, -5, day=booked, drift=True),
        prices=prices,
    )
    bought = absorbed(
        txn(booked, P(HYBRID, ACME, 5, unit=10, unit_in=GBP), P(HYBRID, GBP, -50), prices=prices),
        drift,
    )
    sold = txn(booked, P(HYBRID, ACME, -7, unit=12, unit_in=GBP), P(HYBRID, GBP, 84), prices=prices)
    assert sold.occurred_at > drift.occurred_at  # after the snapshot: not counted by it

    pools, sales = replay([opened, drift, bought, sold], GBP)
    assert sales == [
        Sale(
            transaction_id=sold.id,
            booking_date=booked,
            key=key(HYBRID, ACME),
            quantity=Decimal(7),
            proceeds=Decimal(84),
            cost=Decimal(70),
            realised=Decimal(14),
            fees=ZERO,
            unknown_share=ZERO,
        )
    ]
    assert pools[key(HYBRID, ACME)] == Pool(Decimal(8), ZERO, Decimal(80))
