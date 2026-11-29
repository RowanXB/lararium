from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import insert, text

from lararium.modules.finance import models
from lararium.modules.finance.cashflow import flows
from lararium.modules.finance.cost_pools import replay
from lararium.modules.finance.holding_events import (
    Boundary,
    HoldingInfo,
    HoldingKey,
    Leg,
    load_events,
)
from lararium.modules.finance.instruments import create_instrument, set_hidden
from lararium.modules.finance.ledger import (
    PostingInput,
    TransactionInput,
    post_transaction,
    void_transaction,
)
from lararium.modules.finance.pricing import record_fx_rate, record_price
from lararium.modules.finance.snapshots import record_snapshot
from lararium.modules.finance.system_accounts import get_or_create_system_account
from lararium.modules.finance.valuation import holdings_on_days

from .importing.staging_helpers import isolated_example
from .trading212.test_normalize import META as T212_META
from .trading212.test_normalize import SUMMARY as T212_SUMMARY
from .trading212.test_normalize import Ledger as T212Ledger
from .trading212.test_normalize import _connection as t212_connection
from .trading212.test_normalize import _fill as t212_fill

LON = ZoneInfo("Europe/London")
FIRST, LAST = date(2026, 11, 1), date(2026, 11, 30)


def at(day: date, hour: int = 12) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=LON)


@pytest.fixture
async def unassigned(run):
    return await run(get_or_create_system_account, "unassigned")


@pytest.fixture
async def stock(run, usd):
    return await run(
        create_instrument,
        kind="equity",
        symbol="ACME",
        name="Acme",
        decimals=4,
        quote_instrument_id=usd.id,
        identifiers=[],
    )


@pytest.fixture
async def broker(make_account):
    return await make_account(name="Broker", subtype="broker", balance_mode="transactions")


async def _post(run, day: date, postings: list[PostingInput], **more):
    return await run(
        post_transaction,
        TransactionInput(
            occurred_at=at(day, more.pop("hour", 12)), description="t", postings=postings
        ),
    )


async def _market(run, stock, usd, gbp, day: date) -> None:
    await run(
        record_price,
        instrument_id=stock.id,
        quote_instrument_id=usd.id,
        price=Decimal("110"),
        as_of_date=day,
    )
    await run(
        record_fx_rate,
        base_instrument_id=usd.id,
        quote_instrument_id=gbp.id,
        rate=Decimal("0.8"),
        as_of_date=day,
    )


async def test_trade_legs_and_market(session, run, broker, unassigned, stock, usd, gbp) -> None:
    """A buy as a broker posts it: the security at its cost, the cash, the commission and its
    mirror on Unassigned, each valued on the day in the report currency."""
    day = date(2026, 11, 2)
    await _market(run, stock, usd, gbp, day)
    buy = await _post(
        run,
        day,
        [
            PostingInput(
                broker.id,
                stock.id,
                Decimal("10"),
                cost_per_unit=Decimal("100"),
                cost_instrument_id=usd.id,
            ),
            PostingInput(broker.id, usd.id, Decimal("-1000")),
            PostingInput(broker.id, usd.id, Decimal("-1"), is_fee=True, memo="commission"),
            PostingInput(unassigned, usd.id, Decimal("1")),
        ],
    )

    events = await load_events(session, FIRST, LAST, [], (), currency_id=gbp.id)

    assert events.report_currency_id == gbp.id
    [txn] = events.txns
    assert (txn.id, txn.day, txn.occurred_at, txn.corporate_action) == (
        buy.id,
        day,
        at(day),
        None,
    )
    assert (txn.income_kind, txn.include_in_spending) == (None, None)
    rate = Decimal("0.8")
    assert txn.legs == (
        Leg(0, broker.id, "holding", stock.id, False, Decimal("10"), Decimal("100"), usd.id,
            True, False, Decimal("110") * rate, rate, day, False, False, True),
        Leg(1, broker.id, "holding", usd.id, True, Decimal("-1000"), None, None, False, False,
            rate, None, day, False, False, True),
        Leg(2, broker.id, "holding", usd.id, True, Decimal("-1"), None, None, False, True,
            rate, None, day, False, False, True),
        # The commission's mirror: a trade fee's, so no flow.
        Leg(3, unassigned, "outside", usd.id, True, Decimal("1"), None, None, False, False,
            rate, None, day, False, True, True),
    )  # fmt: skip
    assert events.holdings == {
        HoldingKey(broker.id, stock.id): HoldingInfo("Broker", "ACME", "equity", "transactions"),
        HoldingKey(broker.id, usd.id): HoldingInfo("Broker", "USD", "fiat", "transactions"),
    }


async def test_price_per_unit_is_the_unit(
    session, run, broker, unassigned, stock, usd, gbp
) -> None:
    day = date(2026, 11, 3)
    await _post(
        run,
        day,
        [
            PostingInput(
                broker.id,
                stock.id,
                Decimal("-2"),
                price_per_unit=Decimal("120"),
                price_instrument_id=usd.id,
            ),
            PostingInput(broker.id, usd.id, Decimal("240")),
        ],
    )

    [txn] = (await load_events(session, FIRST, LAST, [], (), currency_id=gbp.id)).txns

    sale = txn.legs[0]
    assert (sale.unit, sale.unit_instrument_id, sale.unit_is_cost) == (
        Decimal("120"),
        usd.id,
        False,
    )
    # No price or rate on the day: no market value.
    assert (sale.market, sale.unit_market) == (None, None)


async def test_sides(session, run, make_account, broker, unassigned, gbp) -> None:
    opening = await run(get_or_create_system_account, "opening_balances")
    in_transit = await run(get_or_create_system_account, "in_transit")
    savings = await make_account(name="Savings ISA", subtype="broker", balance_mode="snapshots")
    pension = await make_account(name="Pension", balance_mode="transactions")
    card = await make_account(
        name="Card", ledger_type="liability", subtype="bank", balance_mode="hybrid"
    )
    day = date(2026, 11, 4)
    sides = [
        (broker.id, "holding"),
        (card.id, "holding"),
        (savings.id, "snapshots"),
        (pension.id, "hidden"),
        (in_transit, "holding"),
        (opening, "opening"),
        (unassigned, "outside"),
    ]
    quantities = ["10", "-2", "3", "4", "5", "-15", "-5"]
    await _post(
        run,
        day,
        [
            PostingInput(account, gbp.id, Decimal(q))
            for (account, _), q in zip(sides, quantities, strict=True)
        ],
    )

    events = await load_events(session, FIRST, LAST, [], [pension.id], currency_id=gbp.id)

    [txn] = events.txns
    assert [(leg.account_id, leg.side) for leg in txn.legs] == sides
    assert set(events.holdings) == {
        HoldingKey(account, gbp.id) for account in (broker.id, card.id, savings.id, in_transit)
    }
    assert events.holdings[HoldingKey(savings.id, gbp.id)].balance_mode == "snapshots"


async def test_in_transit_of_a_hidden_transfer_is_hidden(
    session, run, make_account, broker, gbp
) -> None:
    """valuation leaves out what In transit holds for a transfer to or from a hidden account,
    so its postings there are on the hidden side."""
    in_transit = await run(get_or_create_system_account, "in_transit")
    pension = await make_account(name="Pension", balance_mode="transactions")
    day = date(2026, 11, 5)
    sent = await _post(
        run,
        day,
        [
            PostingInput(broker.id, gbp.id, Decimal("-100")),
            PostingInput(in_transit, gbp.id, Decimal("100")),
        ],
    )
    arrived = await _post(
        run,
        day,
        [
            PostingInput(pension.id, gbp.id, Decimal("100")),
            PostingInput(in_transit, gbp.id, Decimal("-100")),
        ],
        hour=13,
    )
    await session.execute(
        insert(models.Transfer).values(
            from_account_id=broker.id,
            to_account_id=pension.id,
            instrument_id=gbp.id,
            amount=Decimal("100"),
            status="matched",
            out_transaction_id=sent.id,
            in_transaction_id=arrived.id,
            opened_at=at(day),
        )
    )

    hidden = await load_events(session, FIRST, LAST, [], [pension.id], currency_id=gbp.id)
    # The arrival is wholly on the hidden side, so it is no Txn.
    [txn] = hidden.txns
    assert [(leg.account_id, leg.side) for leg in txn.legs] == [
        (broker.id, "holding"),
        (in_transit, "hidden"),
    ]

    shown = await load_events(session, FIRST, LAST, [], (), currency_id=gbp.id)
    assert [[leg.side for leg in t.legs] for t in shown.txns] == [
        ["holding", "holding"],
        ["holding", "holding"],
    ]


async def test_flags_are_the_flow_sql(
    session, run, make_account, broker, unassigned, stock, usd, gbp
) -> None:
    """A leg is a flow's exactly when cashflow.flows returns its posting: a trade's fee
    mirror is none but a rounding posting after it is one, and so is a later posting of the
    fee's amount on another account (only the first is the mirror; one on an account of the
    owner's that holds money is none); a conversion's mirror is
    one, In transit on a transfer to a hidden account is one, and a hidden account's posting
    to In transit with no transfer naming it is none (its transaction is wholly on the
    hidden side)."""
    in_transit = await run(get_or_create_system_account, "in_transit")
    pension = await make_account(name="Pension", balance_mode="transactions")
    costs = await make_account(name="Costs", ledger_type="expense", subtype="other")
    savings = await make_account(name="Savings", balance_mode="transactions")
    day = date(2026, 11, 6)
    buy = await _post(
        run,
        day,
        [
            PostingInput(
                broker.id, stock.id, Decimal("3"), cost_per_unit=Decimal("20"),
                cost_instrument_id=usd.id,
            ),
            PostingInput(broker.id, usd.id, Decimal("-60.15")),
            PostingInput(broker.id, usd.id, Decimal("-1"), is_fee=True),
            # The fee's amount to one of the owner's accounts first: no mirror, money moved.
            PostingInput(savings.id, usd.id, Decimal("1")),
            PostingInput(broker.id, usd.id, Decimal("-1")),
            PostingInput(unassigned, usd.id, Decimal("1")),
            # IBKR's rounding after the fees, on Unassigned too: no mirror, a flow.
            PostingInput(unassigned, usd.id, Decimal("0.15"), memo="rounding"),
            # A cost of the fee's amount, on its own account: spending, not a second mirror.
            PostingInput(broker.id, usd.id, Decimal("-1")),
            PostingInput(costs.id, usd.id, Decimal("1")),
        ],
    )  # fmt: skip
    conversion = await _post(
        run,
        day,
        [
            PostingInput(broker.id, gbp.id, Decimal("-80")),
            PostingInput(
                broker.id, usd.id, Decimal("100"), price_per_unit=Decimal("0.8"),
                price_instrument_id=gbp.id,
            ),
            PostingInput(broker.id, gbp.id, Decimal("-2"), is_fee=True),
            PostingInput(unassigned, gbp.id, Decimal("2")),
        ],
        hour=13,
    )  # fmt: skip
    sent = await _post(
        run,
        day,
        [
            PostingInput(broker.id, gbp.id, Decimal("-50")),
            PostingInput(in_transit, gbp.id, Decimal("50")),
        ],
        hour=14,
    )
    await session.execute(
        insert(models.Transfer).values(
            from_account_id=broker.id,
            to_account_id=pension.id,
            instrument_id=gbp.id,
            amount=Decimal("50"),
            status="matched",
            out_transaction_id=sent.id,
            opened_at=at(day),
        )
    )
    unnamed = await _post(
        run,
        day,
        [
            PostingInput(pension.id, gbp.id, Decimal("-30")),
            PostingInput(in_transit, gbp.id, Decimal("30")),
        ],
        hour=15,
    )

    events = await load_events(session, FIRST, LAST, [], [pension.id], currency_id=gbp.id)
    found = await flows(session, FIRST, LAST, [pension.id], currency_id=gbp.id)

    legs = {txn.id: txn.legs for txn in events.txns}
    assert sorted(
        (txn_id, leg.instrument_id, -leg.quantity)
        for txn_id, txn_legs in legs.items()
        for leg in txn_legs
        if leg.flow
    ) == sorted((f.transaction_id, f.instrument_id, f.quantity) for f in found)
    assert [(leg.flow, leg.fee_mirror, leg.trade) for leg in legs[buy.id]] == [
        (False, False, True),
        (False, False, True),
        (False, False, True),
        (False, False, True),
        (False, False, True),
        (False, True, True),
        (True, False, True),
        (False, False, True),
        (True, False, True),
    ]
    assert [(leg.flow, leg.fee_mirror) for leg in legs[conversion.id]][3] == (True, True)
    assert [(leg.side, leg.flow) for leg in legs[sent.id]] == [
        ("holding", False),
        ("hidden", True),
    ]
    assert [(leg.side, leg.flow) for leg in legs[unnamed.id]] == [
        ("hidden", False),
        ("holding", False),
    ]
    assert not any(leg.trade for leg in legs[conversion.id] + legs[sent.id])


async def test_hidden_instrument_left_out(session, run, make_account, unassigned, gbp) -> None:
    wallet = await make_account(name="Wallet", subtype="wallet", balance_mode="transactions")
    spam = await run(
        create_instrument,
        kind="crypto",
        symbol="SPAM",
        name="Spam",
        decimals=0,
        quote_instrument_id=None,
        identifiers=[],
    )
    await run(set_hidden, spam.id, True)
    day = date(2026, 11, 6)
    await _post(
        run,
        day,
        [
            PostingInput(wallet.id, spam.id, Decimal("5")),
            PostingInput(unassigned, spam.id, Decimal("-5")),
        ],
    )
    mixed = await _post(
        run,
        day,
        [
            PostingInput(wallet.id, gbp.id, Decimal("1")),
            PostingInput(wallet.id, spam.id, Decimal("5")),
            PostingInput(unassigned, gbp.id, Decimal("-1")),
            PostingInput(unassigned, spam.id, Decimal("-5")),
        ],
        hour=13,
    )

    events = await load_events(session, FIRST, LAST, [], (), currency_id=gbp.id)

    [txn] = events.txns
    assert txn.id == mixed.id
    assert [leg.position for leg in txn.legs] == [0, 2]


async def _corporate_action(session, run, day, hour, broker, postings, ibkr_id, action_id):
    row = await _post(run, day, postings, hour=hour)
    await session.execute(
        text(
            "insert into finance.ibkr_corporate_actions"
            " (transaction_id, account_id, ibkr_transaction_id, action_id)"
            " values (:t, :a, :i, :action)"
        ),
        {"t": row.id, "a": broker.id, "i": ibkr_id, "action": action_id},
    )
    return row


async def test_corporate_action_rows_merge(
    session, run, broker, unassigned, stock, usd, gbp
) -> None:
    """IBKR posts each row of an action as its own transaction; the rows of one actionID are
    one Txn, at the earliest row's day and id."""
    new = await run(
        create_instrument,
        kind="equity",
        symbol="NEWCO",
        name="Newco",
        decimals=4,
        quote_instrument_id=usd.id,
        identifiers=[],
    )
    day = date(2026, 11, 9)
    before = await _post(
        run,
        day,
        [
            PostingInput(broker.id, usd.id, Decimal("5")),
            PostingInput(unassigned, usd.id, Decimal("-5")),
        ],
        hour=9,
    )
    first = await _corporate_action(
        session,
        run,
        day,
        10,
        broker,
        [
            PostingInput(broker.id, stock.id, Decimal("-5")),
            PostingInput(unassigned, stock.id, Decimal("5")),
        ],
        "7000001",
        "900001",
    )
    between = await _post(
        run,
        day,
        [
            PostingInput(broker.id, usd.id, Decimal("6")),
            PostingInput(unassigned, usd.id, Decimal("-6")),
        ],
        hour=11,
    )
    await _corporate_action(
        session,
        run,
        day + timedelta(days=1),
        10,
        broker,
        [
            PostingInput(broker.id, new.id, Decimal("10")),
            PostingInput(unassigned, new.id, Decimal("-10")),
        ],
        "7000002",
        "900001",
    )
    other = await _corporate_action(
        session,
        run,
        day + timedelta(days=1),
        11,
        broker,
        [
            PostingInput(broker.id, new.id, Decimal("20")),
            PostingInput(unassigned, new.id, Decimal("-20")),
        ],
        "7000003",
        "900002",
    )

    txns = (await load_events(session, FIRST, LAST, [], (), currency_id=gbp.id)).txns

    assert [(t.id, t.day, t.corporate_action) for t in txns] == [
        (before.id, day, None),
        (first.id, day, f"ibkr:{broker.id}:900001"),
        (between.id, day, None),
        (other.id, day + timedelta(days=1), f"ibkr:{broker.id}:900002"),
    ]
    merged = txns[1]
    assert merged.occurred_at == at(day, 10)
    # Each leg keeps the day of the row it was booked in.
    assert [(leg.position, leg.instrument_id, leg.quantity, leg.day) for leg in merged.legs] == [
        (0, stock.id, Decimal("-5"), day),
        (1, stock.id, Decimal("5"), day),
        (2, new.id, Decimal("10"), day + timedelta(days=1)),
        (3, new.id, Decimal("-10"), day + timedelta(days=1)),
    ]


async def test_corporate_action_loaded_whole(
    session, run, make_account, broker, unassigned, stock, gbp
) -> None:
    """Every row of an action with a row in the range is loaded, those booked outside it
    too, so the event's legs still cancel; an action wholly outside the range is not."""
    other_broker = await make_account(name="Other", subtype="broker", balance_mode="transactions")

    def legs(account, quantity: str) -> list[PostingInput]:
        return [
            PostingInput(account.id, stock.id, Decimal(quantity)),
            PostingInput(unassigned, stock.id, -Decimal(quantity)),
        ]

    before, inside, after = date(2026, 10, 31), FIRST, date(2026, 12, 1)
    head = await _corporate_action(
        session, run, before, 10, broker, legs(broker, "-5"), "7000001", "900001"
    )
    await _corporate_action(
        session, run, inside, 10, broker, legs(broker, "10"), "7000002", "900001"
    )
    await _corporate_action(session, run, after, 10, broker, legs(broker, "1"), "7000003", "900001")
    # The same actionID in another IBKR account, wholly outside the range, is another event.
    await _corporate_action(
        session, run, before, 11, other_broker, legs(other_broker, "3"), "7000004", "900001"
    )
    await _corporate_action(session, run, after, 11, broker, legs(broker, "2"), "7000005", "900002")
    voided = await _corporate_action(
        session, run, inside, 12, broker, legs(broker, "4"), "7000006", "900003"
    )
    await _corporate_action(
        session, run, before, 12, broker, legs(broker, "6"), "7000007", "900003"
    )
    await run(void_transaction, voided.id)

    txns = (await load_events(session, FIRST, LAST, [], (), currency_id=gbp.id)).txns

    [txn] = txns
    assert (txn.id, txn.day, txn.corporate_action) == (head.id, before, f"ibkr:{broker.id}:900001")
    assert [(leg.quantity, leg.day) for leg in txn.legs if leg.account_id == broker.id] == [
        (Decimal("-5"), before),
        (Decimal("10"), inside),
        (Decimal("1"), after),
    ]


async def test_trading212_corporate_action_never_merges(session, run, gbp) -> None:
    connection = await t212_connection(run)
    item = t212_fill(type="CASH_AND_STOCK_ACQUISITION", price=Decimal(0))
    item["order"]["side"] = "SELL"
    item["fill"]["walletImpact"] |= {"netValue": Decimal("30"), "taxes": []}
    await T212Ledger(session, connection).normalize(T212_SUMMARY, T212_META, ("orders", item))
    fill_id = (
        await session.execute(
            text("select id from finance.transactions where external_id = 'order:700001'")
        )
    ).scalar_one()

    txns = (
        await load_events(session, date(2026, 3, 1), date(2026, 3, 31), [], (), currency_id=gbp.id)
    ).txns

    # The connector posts other records of the month too; only the fill is a corporate action.
    assert [(t.id, t.corporate_action) for t in txns if t.corporate_action] == [
        (fill_id, f"trading212:{fill_id}")
    ]


async def test_void_ignored(session, run, broker, unassigned, gbp) -> None:
    day = date(2026, 11, 10)
    kept = await _post(
        run,
        day,
        [
            PostingInput(broker.id, gbp.id, Decimal("7")),
            PostingInput(unassigned, gbp.id, Decimal("-7")),
        ],
    )
    voided = await _post(
        run,
        day,
        [
            PostingInput(broker.id, gbp.id, Decimal("9")),
            PostingInput(unassigned, gbp.id, Decimal("-9")),
        ],
    )
    await run(void_transaction, voided.id)

    events = await load_events(session, FIRST, LAST, [day], (), currency_id=gbp.id)

    assert [t.id for t in events.txns] == [kept.id]
    assert events.boundaries[day][HoldingKey(broker.id, gbp.id)].quantity == Decimal("7")


async def test_only_the_range_is_loaded(session, run, broker, unassigned, gbp) -> None:
    for day in (date(2026, 10, 31), FIRST, LAST, date(2026, 12, 1)):
        await _post(
            run,
            day,
            [
                PostingInput(broker.id, gbp.id, Decimal("1")),
                PostingInput(unassigned, gbp.id, Decimal("-1")),
            ],
        )

    txns = (await load_events(session, FIRST, LAST, [], (), currency_id=gbp.id)).txns

    assert [t.day for t in txns] == [FIRST, LAST]


async def test_boundaries_match_holdings_on_days(
    session, run, make_account, broker, unassigned, stock, usd, gbp
) -> None:
    savings = await make_account(name="Savings")
    pension = await make_account(name="Pension", balance_mode="transactions")
    in_transit = await run(get_or_create_system_account, "in_transit")
    await run(
        record_snapshot,
        account_id=savings.id,
        instrument_id=gbp.id,
        quantity=Decimal("500"),
        as_of=at(date(2026, 11, 2)),
    )
    await _market(run, stock, usd, gbp, date(2026, 11, 1))
    for day, legs in (
        (date(2026, 11, 1), ((broker.id, stock.id, "3"), (unassigned, stock.id, "-3"))),
        (date(2026, 11, 2), ((broker.id, gbp.id, "40"), (in_transit, gbp.id, "-40"))),
        (date(2026, 11, 3), ((pension.id, gbp.id, "60"), (unassigned, gbp.id, "-60"))),
    ):
        await _post(run, day, [PostingInput(a, i, Decimal(q)) for a, i, q in legs])
    days = [date(2026, 10, 31), date(2026, 11, 2), date(2026, 11, 4)]

    for excluded, currency in (((), gbp), ([pension.id], gbp), ((), usd)):
        events = await load_events(session, FIRST, LAST, days, excluded, currency_id=currency.id)
        on_days = await holdings_on_days(session, days, excluded, currency_id=currency.id)
        assert events.boundaries == {
            day: {
                HoldingKey(h.account_id, h.instrument_id): Boundary(
                    h.quantity, h.value, h.balance_mode, h.snapshot_date
                )
                for h in rows
            }
            for day, rows in on_days.items()
        }
        # Every holding at a boundary is described, as is every one a leg is on.
        for rows in on_days.values():
            for h in rows:
                info = events.holdings[HoldingKey(h.account_id, h.instrument_id)]
                assert (info.account_name, info.symbol, info.balance_mode) == (
                    h.account_name,
                    h.symbol,
                    h.balance_mode,
                )
    assert events.boundaries[date(2026, 10, 31)] == {}
    saved = events.boundaries[date(2026, 11, 4)][HoldingKey(savings.id, gbp.id)]
    assert (saved.quantity, saved.balance_mode, saved.snapshot_date) == (
        Decimal("500"),
        "snapshots",
        date(2026, 11, 2),
    )
    assert events.holdings[HoldingKey(broker.id, stock.id)].kind == "equity"
    assert events.holdings[HoldingKey(in_transit, gbp.id)].kind == "fiat"


async def _booked(run, occurred: datetime, booked: date, account, money, quantity, unassigned):
    """A posting on the account that occurred at the moment, booked on the day."""
    q = Decimal(quantity)
    return await run(
        post_transaction,
        TransactionInput(
            occurred_at=occurred,
            booking_date=booked,
            description="t",
            postings=[
                PostingInput(account.id, money.id, q),
                PostingInput(unassigned, money.id, -q),
            ],
        ),
    )


async def _snapshot(run, account, money, quantity, as_of: datetime, day: date | None = None):
    return await run(
        record_snapshot,
        account_id=account.id,
        instrument_id=money.id,
        quantity=Decimal(quantity),
        as_of=as_of,
        as_of_date=day,
    )


async def test_hybrid_snapshot_drift(session, run, make_account, unassigned, gbp) -> None:
    """A hybrid account's snapshot is a Txn of drift legs, its id the snapshot's: on its day,
    what it changes that no posting explains; and on a later day, minus a posting booked then
    that occurred before the snapshot's moment (valuation absorbs it). Of several snapshots
    on a day, only the last counts; a snapshots account and a hidden one have no drift."""
    pot = await make_account(name="Pot", subtype="savings_pot", balance_mode="hybrid")
    hidden = await make_account(name="Hidden", subtype="savings_pot", balance_mode="hybrid")
    isa = await make_account(name="ISA", subtype="broker")  # snapshots mode
    third, tenth = date(2026, 11, 3), date(2026, 11, 10)
    await _booked(run, at(date(2026, 10, 20)), date(2026, 10, 20), pot, gbp, 100, unassigned)
    await _booked(run, at(third, 10), third, pot, gbp, 10, unassigned)
    first = await _snapshot(run, pot, gbp, 150, at(third, 18))
    await _booked(run, at(third, 20), third, pot, gbp, 5, unassigned)  # counts after it
    await _booked(run, at(third, 9), date(2026, 11, 6), pot, gbp, 7, unassigned)  # absorbed
    await _snapshot(run, pot, gbp, 999, at(tenth, 12))
    last = await _snapshot(run, pot, gbp, 200, at(tenth, 15))
    await _snapshot(run, hidden, gbp, 50, at(third, 18))
    await _snapshot(run, isa, gbp, 50, at(third, 18))

    events = await load_events(session, FIRST, LAST, [], [hidden.id], currency_id=gbp.id)

    drifts = [t for t in events.txns if any(leg.drift for leg in t.legs)]
    assert [(t.id, t.day, t.occurred_at) for t in drifts] == [
        (first.id, third, at(third, 18)),
        (last.id, tenth, at(tenth, 15)),
    ]
    assert [[(leg.day, leg.quantity) for leg in t.legs] for t in drifts] == [
        # 150 less the 110 posted by its moment; the 7 booked on the 6th it already held.
        [(third, Decimal(40)), (date(2026, 11, 6), Decimal(-7))],
        # 200 less the 155 held the day before.
        [(tenth, Decimal(45))],
    ]
    leg = drifts[0].legs[0]
    assert (leg.account_id, leg.side, leg.instrument_id, leg.fiat, leg.market) == (
        pot.id,
        "holding",
        gbp.id,
        True,
        Decimal(1),
    )
    assert (leg.unit, leg.is_fee, leg.flow, leg.fee_mirror, leg.trade) == (
        None,
        False,
        False,
        False,
        False,
    )
    assert events.holdings[HoldingKey(pot.id, gbp.id)].balance_mode == "hybrid"
    # Booking order: the drift on the 3rd after the 10:00 posting, before the 20:00 one.
    assert [t.day for t in events.txns] == sorted(t.day for t in events.txns)

    # Ending before the 6th: the first snapshot's legs are the same, the one taking back the
    # 7 too (cost_pools splits the snapshot's day by it), and the later ones are none.
    early = await load_events(session, FIRST, third, [], [hidden.id], currency_id=gbp.id)
    assert [
        (t.id, [(leg.day, leg.quantity) for leg in t.legs])
        for t in early.txns
        if any(leg.drift for leg in t.legs)
    ] == [(first.id, [(third, Decimal(40)), (date(2026, 11, 6), Decimal(-7))])]


async def _trade(run, account, stock, usd, quantity, price, occurred: datetime, booked: date):
    """A buy (or a sale, negative) of the stock at the price in dollars, paid in cash."""
    q, unit = Decimal(quantity), Decimal(price)
    priced = (
        {"cost_per_unit": unit, "cost_instrument_id": usd.id}
        if q > 0
        else {
            "price_per_unit": unit,
            "price_instrument_id": usd.id,
        }
    )
    return await run(
        post_transaction,
        TransactionInput(
            occurred_at=occurred,
            booking_date=booked,
            description="t",
            postings=[
                PostingInput(account.id, stock.id, q, **priced),
                PostingInput(account.id, usd.id, -q * unit),
            ],
        ),
    )


@pytest.mark.parametrize("on_booking_day", [False, True])
async def test_count_taken_back_is_the_first_counting_snapshots(
    session, run, make_account, stock, usd, on_booking_day
) -> None:
    """A sale booked after two snapshots that both counted it: the first took it into its
    drift, so the count comes back to that one, whether or not a snapshot is on the booking
    day, and the sale takes the cost it had (review of PR 59, round 3)."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="hybrid")
    first, booked = date(2026, 11, 3), date(2026, 11, 5)
    await _trade(run, broker, stock, usd, 10, 10, at(date(2026, 11, 1)), date(2026, 11, 1))
    sale = await _trade(run, broker, stock, usd, -5, 12, at(first, 9), booked)
    snapshots = [first, date(2026, 11, 4)] + ([booked] if on_booking_day else [])
    for day in snapshots:
        await _snapshot(run, broker, stock, 5, at(day, 18))

    events = await load_events(session, FIRST, LAST, [], (), currency_id=usd.id)
    drifts = [t for t in events.txns if t.legs and all(leg.drift for leg in t.legs)]
    assert [[(leg.day, leg.quantity) for leg in t.legs] for t in drifts] == [
        [(first, Decimal(-5)), (booked, Decimal(5))]
    ]
    pools, sales = replay(events.txns, usd.id)
    [sold] = sales
    assert (sold.transaction_id, sold.cost, sold.realised, sold.unknown_share) == (
        sale.id,
        Decimal(50),
        Decimal(10),
        Decimal(0),
    )
    pool = pools[HoldingKey(broker.id, stock.id)]
    assert (pool.quantity, pool.unknown_quantity, pool.cost) == (5, 0, 50)


HYBRID_DAYS = 16  # from 28 October
STORY_START = date(2026, 10, 28)


@st.composite
def hybrid_stories(draw):
    """Postings and snapshots of one hybrid holding: postings booked up to a day before or
    three after they occur, snapshots dated a day either side of their moment."""
    moment = st.tuples(st.integers(0, HYBRID_DAYS - 1), st.integers(0, 23))
    postings = draw(
        st.lists(st.tuples(moment, st.integers(-1, 3), st.integers(-500, 500)), max_size=12)
    )
    snapshots = draw(
        st.lists(st.tuples(moment, st.integers(-1, 1), st.integers(0, 1000)), max_size=6)
    )
    return postings, snapshots


@settings(max_examples=25)
@given(story=hybrid_stories())
async def test_drift_explains_every_day(session, run, make_account, unassigned, gbp, story):
    """However the postings are booked and the snapshots dated, a hybrid holding's legs and
    drift legs booked on a day are exactly valuation's change of its quantity that day, so
    no change is left for the gains' fallback."""
    async with isolated_example(session):
        pot = await make_account(name="Pot", subtype="savings_pot", balance_mode="hybrid")
        postings, snapshots = story
        for (day, hour), delay, amount in postings:
            occurred = at(STORY_START + timedelta(days=day), hour)
            booked = occurred.date() + timedelta(days=delay)
            if amount:
                await _booked(run, occurred, booked, pot, gbp, amount, unassigned)
        for n, ((day, hour), shift, quantity) in enumerate(snapshots):
            # Each its own moment, so no two tie on the day, the moment and the recording.
            as_of = at(STORY_START + timedelta(days=day), hour).replace(minute=n)
            await _snapshot(run, pot, gbp, quantity, as_of, as_of.date() + timedelta(days=shift))

        first, last = FIRST - timedelta(days=3), STORY_START + timedelta(days=HYBRID_DAYS + 3)
        days = [
            first - timedelta(days=1) + timedelta(days=n) for n in range((last - first).days + 2)
        ]
        events = await load_events(session, first, last, days, (), currency_id=gbp.id)
        key = HoldingKey(pot.id, gbp.id)
        booked_on: dict[date, Decimal] = {}
        for txn in events.txns:
            for leg in txn.legs:
                if HoldingKey(leg.account_id, leg.instrument_id) == key:
                    booked_on[leg.day] = booked_on.get(leg.day, Decimal(0)) + leg.quantity

        def held(day: date) -> Decimal:
            boundary = events.boundaries[day].get(key)
            return boundary.quantity if boundary else Decimal(0)

        for before, day in pairwise(days):
            assert held(day) - held(before) == booked_on.get(day, Decimal(0)), day


@st.composite
def counted_trades(draw):
    """Buys and sales of one stock, a sale booked up to three days after it occurs (a buy
    counted early arrives of unknown cost, so buys are booked on their day), and snapshots
    at moments of the days."""
    moment = st.tuples(st.integers(0, 9), st.integers(0, 23))
    trades = draw(
        st.lists(
            st.tuples(
                moment, st.integers(0, 3), st.integers(-6, 10).filter(bool), st.integers(1, 20)
            ),
            max_size=8,
        )
    )
    snapshots = draw(st.lists(st.tuples(st.integers(0, 12), st.integers(0, 23)), max_size=6))
    return trades, snapshots


@settings(max_examples=40)
@given(story=counted_trades())
# A sale counted early, with a buy and a sale in between (review of PR 59, round 4).
@example(
    story=(
        [((0, 9), 0, 10, 10), ((1, 9), 2, -5, 12), ((2, 9), 0, 5, 30), ((2, 10), 0, -5, 20)],
        [(1, 18)],
    )
)
async def test_snapshots_of_the_true_balance_change_no_cost(
    session, run, make_account, stock, usd, story
):
    """Snapshots that show what the account held at their moment only count sales early:
    every sale's cost and the pool are those of the same trades with no snapshots, however
    many snapshots counted a sale (review of PR 59, rounds 3 and 4)."""
    trades, snapshot_moments = story
    timed = [
        (
            at(STORY_START + timedelta(days=day), hour).replace(minute=n),
            delay if quantity < 0 else 0,
            quantity,
            price,
        )
        for n, ((day, hour), delay, quantity, price) in enumerate(trades)
    ]

    def never_short(order) -> bool:
        held = 0
        for _, _, quantity, _ in order:
            held += quantity
            if held < 0:
                return False
        return True

    assume(never_short(sorted(timed, key=lambda t: t[0])))
    assume(never_short(sorted(timed, key=lambda t: (t[0].date() + timedelta(days=t[1]), t[0]))))
    async with isolated_example(session):
        hybrid = await make_account(name="Hybrid", subtype="broker", balance_mode="hybrid")
        plain = await make_account(name="Plain", subtype="broker", balance_mode="transactions")
        for occurred, delay, quantity, price in timed:
            booked = occurred.date() + timedelta(days=delay)
            for account in (hybrid, plain):
                await _trade(run, account, stock, usd, quantity, price, occurred, booked)
        for n, (day, hour) in enumerate(snapshot_moments):
            as_of = at(STORY_START + timedelta(days=day), hour).replace(minute=30 + n)
            held = sum((q for occurred, _, q, _ in timed if occurred <= as_of), 0)
            await _snapshot(run, hybrid, stock, held, as_of)

        events = await load_events(
            session, STORY_START, STORY_START + timedelta(days=20), [], (), currency_id=usd.id
        )
        pools, sales = replay(events.txns, usd.id)

        def of(account):
            pool = pools.get(HoldingKey(account.id, stock.id))
            sold = [
                (s.booking_date, s.quantity, s.cost, s.realised, s.unknown_share)
                for s in sales
                if s.key.account_id == account.id
            ]
            return (pool.quantity, pool.unknown_quantity, pool.cost) if pool else None, sold

        assert of(hybrid) == of(plain)
