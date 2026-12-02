"""The holdings' gains in the cash-flow and income reports, and the reconciliation of their
income less spending with net worth's change (investment returns design §4.2, §4.4, §4.6).
Amounts, names and dates are invented."""

import time
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lararium.api.app import create_app
from lararium.config import Settings
from lararium.modules.finance import models
from lararium.modules.finance.accounts import close_account
from lararium.modules.finance.cashflow import CashFlow, cash_flow
from lararium.modules.finance.errors import FinanceValidationError
from lararium.modules.finance.gain_reports import MAX_DAILY_DAYS, holding_gains
from lararium.modules.finance.gains import Reconciliation
from lararium.modules.finance.income import IncomeGain, income_report
from lararium.modules.finance.instruments import create_instrument
from lararium.modules.finance.ledger import (
    PostingInput,
    TransactionDetails,
    TransactionInput,
    post_transaction,
)
from lararium.modules.finance.report_currency import report_currency
from lararium.modules.finance.snapshots import record_snapshot
from lararium.modules.finance.system_accounts import get_or_create_system_account
from lararium.modules.finance.valuation import (
    MAX_SERIES_DAYS,
    holdings_on_days,
)

from ..api.overrides import use_session
from .importing.staging_helpers import isolated_example

LON = ZoneInfo("Europe/London")
START, END = date(2026, 10, 1), date(2026, 11, 30)
BEFORE = START - timedelta(days=1)
SETUP = date(2026, 9, 20)  # what is held before the range is posted on this day
DAYS = (END - START).days + 1
BUCKETS = ("day", "week", "month")
ZERO = Decimal(0)
P = PostingInput


def at(day: date, hour: int = 12) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=LON)


def r12(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal(1).scaleb(-12), rounding=ROUND_HALF_UP)


@pytest.fixture
async def unassigned(run):
    return await run(get_or_create_system_account, "unassigned")


@pytest.fixture
async def opening(run):
    return await run(get_or_create_system_account, "opening_balances")


async def _post(run, day: date, postings: list[PostingInput], hour: int = 12, **details):
    return await run(
        post_transaction,
        TransactionInput(
            occurred_at=at(day, hour),
            description="t",
            postings=postings,
            details=TransactionDetails(**details),
        ),
    )


async def _prices(session: AsyncSession, instrument, quote, by_day: dict[date, Decimal]) -> None:
    await session.execute(
        insert(models.Price),
        [
            {
                "instrument_id": instrument.id,
                "quote_instrument_id": quote.id,
                "price": price,
                "as_of_date": day,
                "source": "manual",
            }
            for day, price in by_day.items()
        ],
    )


async def _rates(session: AsyncSession, base, quote, by_day: dict[date, Decimal]) -> None:
    await session.execute(
        insert(models.FxRate),
        [
            {
                "base_instrument_id": base.id,
                "quote_instrument_id": quote.id,
                "rate": rate,
                "as_of_date": day,
                "source": "manual",
            }
            for day, rate in by_day.items()
        ],
    )


async def _net_worth(session, day: date, excluded, currency_id) -> Decimal:
    """Net worth at the end of the day as the gains value a boundary: each holding's value
    rounded once to the reports' scale, then added up."""
    [holdings] = (
        await holdings_on_days(session, [day], excluded, currency_id=currency_id)
    ).values()
    assert all(h.status == "ok" for h in holdings), holdings
    return sum((r12(h.value) for h in holdings if h.value is not None), ZERO)


def _explained(flow: CashFlow) -> Decimal:
    r = flow.reconciliation
    return flow.net + r.moved_in_kind + r.non_trade_coin_fees + r.unexplained - r.not_spending


def _offset(day: int) -> date:
    return START + timedelta(days=day)


ON_A_DAY = st.integers(0, DAYS - 1)


@st.composite
def ledgers(draw):
    """Two months of a ledger in GBP, USD and BTC with a price and a rate every day: money
    in and out (some the source marks not spending), trades with fees, a conversion, own
    transfers in money and in kind, a coin reward, an arrival in kind, a coin spent on a
    network fee, an opening balance, moves to and from a hidden account, and a hybrid
    account's snapshots: of its dollars, with a posting booked days after it occurred, and of
    coins it buys and sells around the snapshot."""
    pair = lambda low, high: st.tuples(ON_A_DAY, st.integers(low, high))  # noqa: E731
    return {
        # BTC in USD cents and USD in GBP (in 1/10000), for BEFORE and every day of the range
        "btc": draw(
            st.lists(st.integers(2_000_000, 6_000_000), min_size=DAYS + 1, max_size=DAYS + 1)
        ),
        "usd": draw(st.lists(st.integers(7000, 9000), min_size=DAYS + 1, max_size=DAYS + 1)),
        # (account, cents, day, include_in_spending)
        "cash": draw(
            st.lists(
                st.tuples(
                    st.sampled_from(["bank", "bank2", "exchange"]),
                    st.integers(-50_000, 50_000).filter(bool),
                    ON_A_DAY,
                    st.sampled_from([None, None, False]),
                ),
                max_size=5,
            )
        ),
        # (day, buy, satoshis, basis points off the market, fee in cents, fee paid in BTC)
        "trades": draw(
            st.lists(
                st.tuples(
                    ON_A_DAY,
                    st.booleans(),
                    st.integers(10_000, 5_000_000),
                    st.integers(-300, 300),
                    st.integers(0, 2_000),
                    st.booleans(),
                ),
                min_size=1,
                max_size=3,
            )
        ),
        # (day, pence, basis points of spread)
        "conversion": draw(st.tuples(ON_A_DAY, st.integers(100, 100_000), st.integers(-200, 200))),
        "transfer": draw(pair(1, 100_000)),
        "in_kind": draw(pair(1, 10_000_000)),
        "reward": draw(pair(1, 1_000_000)),
        "arrival": draw(pair(1, 1_000_000)),
        "coin_fee": draw(pair(1, 100_000)),
        "opening": draw(pair(1, 10_000_000)),
        "hidden_out": draw(pair(1, 100_000)),
        "hidden_in": draw(pair(1, 100_000)),
        "not_spending": draw(pair(1, 100_000)),
        # (day of a posting, its cents, day of the snapshot, its cents)
        "hybrid": draw(
            st.tuples(ON_A_DAY, st.integers(-50_000, 50_000), ON_A_DAY, st.integers(0, 500_000))
        ),
        # (day it occurred, days later it is booked, cents)
        "late": draw(st.tuples(ON_A_DAY, st.integers(0, 4), st.integers(-20_000, 20_000))),
        # (day of a buy, its satoshis, day of a snapshot, its satoshis, day of a sale, its
        # satoshis)
        "hybrid_coin": draw(
            st.tuples(
                ON_A_DAY,
                st.integers(10_000, 1_000_000),
                ON_A_DAY,
                st.integers(0, 2_000_000),
                ON_A_DAY,
                st.integers(10_000, 1_000_000),
            )
        ),
    }


async def _build(session, run, make_account, unassigned, opening, gbp, usd, btc, s) -> list:
    """The scenario posted; the hidden account's id, the accounts to leave out."""
    bank = await make_account(name="Bank", balance_mode="transactions")
    bank2 = await make_account(name="Bank 2", balance_mode="transactions")
    exchange = await make_account(name="Exchange", subtype="wallet", balance_mode="transactions")
    wallet = await make_account(name="Wallet", subtype="wallet", balance_mode="transactions")
    late = await make_account(name="Late", subtype="wallet", balance_mode="transactions")
    hybrid = await make_account(name="Hybrid", balance_mode="hybrid")
    hidden = await make_account(name="Pot", subtype="savings_pot", balance_mode="transactions")
    cents = Decimal("0.01")

    days = [BEFORE + timedelta(days=n) for n in range(DAYS + 1)]
    btc_usd = {day: Decimal(c) * cents for day, c in zip(days, s["btc"], strict=True)}
    usd_gbp = {day: Decimal(r).scaleb(-4) for day, r in zip(days, s["usd"], strict=True)}
    # What the setup is valued at.
    btc_usd[SETUP], usd_gbp[SETUP] = Decimal(30000), Decimal("0.8")
    await _prices(session, btc, usd, btc_usd)
    await _rates(session, usd, gbp, usd_gbp)

    # Held before the range.
    await _post(
        run, SETUP, [P(bank.id, gbp.id, Decimal(5000)), P(unassigned, gbp.id, Decimal(-5000))]
    )
    await _post(
        run, SETUP, [P(hidden.id, gbp.id, Decimal(9000)), P(unassigned, gbp.id, Decimal(-9000))]
    )
    await _post(
        run, SETUP, [P(exchange.id, usd.id, Decimal(50000)), P(unassigned, usd.id, Decimal(-50000))]
    )
    await _post(
        run, SETUP, [P(exchange.id, btc.id, Decimal("0.5")), P(unassigned, btc.id, Decimal("-0.5"))]
    )
    await _post(
        run, SETUP, [P(wallet.id, btc.id, Decimal("0.2")), P(unassigned, btc.id, Decimal("-0.2"))]
    )
    await run(
        record_snapshot,
        account_id=hybrid.id,
        instrument_id=usd.id,
        quantity=Decimal(1000),
        as_of=at(SETUP, 18),
    )

    accounts = {"bank": (bank, gbp), "bank2": (bank2, gbp), "exchange": (exchange, usd)}
    for which, amount, day, counted in s["cash"]:
        account, money = accounts[which]
        q = Decimal(amount) * cents
        extra = {} if counted is None else {"include_in_spending": counted}
        await _post(
            run, _offset(day), [P(account.id, money.id, q), P(unassigned, money.id, -q)], **extra
        )

    for day, buy, sats, bps, fee, fee_in_btc in s["trades"]:
        when = _offset(day)
        q = Decimal(sats).scaleb(-8)
        unit = (btc_usd[when] * (1 + Decimal(bps).scaleb(-4))).quantize(cents)
        paid = (q * unit).quantize(cents)
        if buy:
            legs = [
                P(exchange.id, btc.id, q, cost_per_unit=unit, cost_instrument_id=usd.id),
                P(exchange.id, usd.id, -paid),
            ]
        else:
            legs = [
                P(exchange.id, btc.id, -q, price_per_unit=unit, price_instrument_id=usd.id),
                P(exchange.id, usd.id, paid),
            ]
        if fee:
            fee_in, amount = (btc, Decimal(fee).scaleb(-8)) if fee_in_btc else (usd, fee * cents)
            legs += [
                P(exchange.id, fee_in.id, -amount, is_fee=True, memo="commission"),
                P(unassigned, fee_in.id, amount),
            ]
        await _post(run, when, legs)

    day, pence, spread = s["conversion"]
    when = _offset(day)
    sold = Decimal(pence) * cents
    bought = (sold / usd_gbp[when] * (1 + Decimal(spread).scaleb(-4))).quantize(cents)
    # The dealer's rate, which the spread puts off the day's.
    dealt = (sold / bought).quantize(Decimal(1).scaleb(-10))
    await _post(
        run,
        when,
        [
            P(bank.id, gbp.id, -sold),
            P(bank.id, usd.id, bought, price_per_unit=dealt, price_instrument_id=gbp.id),
        ],
    )

    day, pence = s["transfer"]
    q = Decimal(pence) * cents
    await _post(run, _offset(day), [P(bank.id, gbp.id, -q), P(bank2.id, gbp.id, q)])

    def sats(n: int) -> Decimal:
        return Decimal(n).scaleb(-8)

    day, n = s["in_kind"]
    await _post(
        run, _offset(day), [P(exchange.id, btc.id, -sats(n)), P(wallet.id, btc.id, sats(n))]
    )
    day, n = s["reward"]
    await _post(
        run,
        _offset(day),
        [P(wallet.id, btc.id, sats(n)), P(unassigned, btc.id, -sats(n))],
        income_kind="reward",
    )
    day, n = s["arrival"]
    await _post(run, _offset(day), [P(wallet.id, btc.id, sats(n)), P(unassigned, btc.id, -sats(n))])
    day, n = s["coin_fee"]
    await _post(
        run,
        _offset(day),
        [
            P(wallet.id, btc.id, -sats(n), is_fee=True, memo="network fee"),
            P(unassigned, btc.id, sats(n)),
        ],
    )
    day, n = s["opening"]
    await _post(run, _offset(day), [P(late.id, btc.id, sats(n)), P(opening, btc.id, -sats(n))])

    day, pence = s["hidden_out"]
    q = Decimal(pence) * cents
    await _post(run, _offset(day), [P(bank.id, gbp.id, -q), P(hidden.id, gbp.id, q)])
    day, pence = s["hidden_in"]
    q = Decimal(pence) * cents
    await _post(run, _offset(day), [P(hidden.id, gbp.id, -q), P(bank.id, gbp.id, q)])
    day, pence = s["not_spending"]
    q = Decimal(pence) * cents
    await _post(
        run,
        _offset(day),
        [P(bank.id, gbp.id, -q), P(unassigned, gbp.id, q)],
        include_in_spending=False,
    )

    posted_on, amount, snapped_on, quantity = s["hybrid"]
    if amount:
        q = Decimal(amount) * cents
        await _post(run, _offset(posted_on), [P(hybrid.id, usd.id, q), P(unassigned, usd.id, -q)])
    await run(
        record_snapshot,
        account_id=hybrid.id,
        instrument_id=usd.id,
        quantity=Decimal(quantity) * cents,
        as_of=at(_offset(snapped_on), 18),
    )
    occurred, delay, amount = s["late"]
    if amount:
        q = Decimal(amount) * cents
        await run(
            post_transaction,
            TransactionInput(
                occurred_at=at(_offset(occurred), 9),
                booking_date=min(_offset(occurred + delay), END),
                description="t",
                postings=[P(hybrid.id, usd.id, q), P(unassigned, usd.id, -q)],
            ),
        )

    bought_on, bought, snapped_on, held, sold_on, sold = s["hybrid_coin"]
    for day, n, sign in ((bought_on, bought, 1), (sold_on, sold, -1)):
        when = _offset(day)
        q, unit = sats(n), btc_usd[when]
        legs = (
            [P(hybrid.id, btc.id, q, cost_per_unit=unit, cost_instrument_id=usd.id)]
            if sign > 0
            else [P(hybrid.id, btc.id, -q, price_per_unit=unit, price_instrument_id=usd.id)]
        )
        paid = (q * unit).quantize(cents)
        await _post(
            run, when, [*legs, P(hybrid.id, usd.id, -sign * paid)], hour=10 + 4 * (sign < 0)
        )
    await run(
        record_snapshot,
        account_id=hybrid.id,
        instrument_id=btc.id,
        quantity=sats(held),
        as_of=at(_offset(snapped_on), 12),
    )
    return [hidden.id]


@pytest.mark.parametrize("code", [None, "USD"])  # the setting's (GBP), or one asked for
@settings(max_examples=25)
@given(scenario=ledgers())
async def test_identity_with_net_worth(
    session, run, make_account, unassigned, opening, gbp, usd, btc, code, scenario
) -> None:
    """Net worth's change is income less spending (with the gains) and the reconciliation's
    parts, exactly at the reports' scale, whatever the bucket, in the setting's currency or
    another."""
    async with isolated_example(session):
        excluded = await _build(
            session, run, make_account, unassigned, opening, gbp, usd, btc, scenario
        )
        currency = await report_currency(session, code)
        assert currency.code == (code or "GBP")
        asked = None if code is None else currency
        change = await _net_worth(session, END, excluded, currency.id) - await _net_worth(
            session, BEFORE, excluded, currency.id
        )
        for bucket in BUCKETS:
            flow = await cash_flow(session, START, END, bucket, excluded, currency=asked)
            assert flow.missing_count == 0
            assert flow.reconciliation.not_spending > 0
            assert change == _explained(flow), bucket


@settings(max_examples=25)
@given(scenario=ledgers())
async def test_income_page_agrees_with_overview(
    session, run, make_account, unassigned, opening, gbp, usd, btc, scenario
) -> None:
    """The Income page's total, money moved in from the hidden account and the gains
    included, is the cash-flow report's income (income-categories goal 7), by period and by
    category too; its gains add up to the gain categories."""
    async with isolated_example(session):
        excluded = await _build(
            session, run, make_account, unassigned, opening, gbp, usd, btc, scenario
        )
        for bucket in BUCKETS:
            report = await income_report(session, START, END, bucket, excluded)
            flow = await cash_flow(session, START, END, bucket, excluded)
            assert report.total == flow.income
            assert report.missing_count == flow.missing_count
            assert report.reconciliation == flow.reconciliation
            assert [(p.start, p.total) for p in report.periods] == [
                (p.start, p.income) for p in flow.periods
            ]
            assert sum((c.amount for c in report.categories), ZERO) == report.total
            assert {c.category: c.amount for c in report.categories if c.amount} == {
                c.category: c.income for c in flow.categories if c.income
            }
            assert any(e.hidden_account_name == "Pot" for e in report.entries)
            for name in ("investment", "fx"):
                listed = sum((g.amount for g in report.gains if g.category == name), ZERO)
                total = sum((c.amount for c in report.categories if c.category == name), ZERO)
                assert listed == total
            assert report.fees == sum((g.fees for g in report.gains), ZERO)


async def test_closed_account_no_gain(session, run, make_account, unassigned, gbp, usd) -> None:
    """An account emptied and closed mid-range has its fx gain up to the close, and none
    after it: dropped from net worth once closed is no loss, and a rate moving afterwards
    is no gain (Review Focus 1)."""
    bank = await make_account(name="Bank", balance_mode="transactions")
    old = await make_account(name="Old dollars", balance_mode="transactions")
    moved = date(2026, 10, 5)  # the rate moves inside the range, before the close
    await _rates(
        session,
        usd,
        gbp,
        {
            SETUP: Decimal("0.8"),
            moved: Decimal("0.85"),
            date(2026, 10, 20): Decimal("0.9"),
            date(2026, 11, 3): Decimal("0.7"),
        },
    )
    await _post(run, SETUP, [P(old.id, usd.id, Decimal(100)), P(unassigned, usd.id, Decimal(-100))])
    emptied = date(2026, 10, 10)
    await _post(
        run,
        emptied,
        [
            P(
                old.id,
                usd.id,
                Decimal(-100),
                price_per_unit=Decimal("0.85"),
                price_instrument_id=gbp.id,
            ),
            P(bank.id, gbp.id, Decimal(85)),
        ],
    )
    await run(close_account, old.id, emptied)

    # 100 dollars from 0.80 to 0.85 before the close: 5 GBP, in the period holding 5 Oct.
    for bucket, period in ((None, START), ("day", moved), ("week", moved), ("month", START)):
        gains = await holding_gains(session, START, END, bucket, (), currency_id=gbp.id)
        assert [
            (g.key.account_id, g.key.instrument_id, g.period, g.category, g.amount)
            for g in gains.gains
        ] == [(old.id, usd.id, period, "fx", Decimal(5))], bucket
        assert gains.missing_count == 0
        assert gains.reconciliation == Reconciliation(ZERO, ZERO, ZERO, ZERO)
    flow = await cash_flow(session, START, END, "day")
    assert (flow.income, flow.spending, flow.missing_count) == (Decimal(5), 0, 0)
    assert [p.start for p in flow.periods if p.income] == [moved]
    assert flow.reconciliation == Reconciliation(ZERO, ZERO, ZERO, ZERO)


async def test_missing_fx_in_chosen_currency(
    session, run, make_account, unassigned, gbp, usd
) -> None:
    """In a currency with no rate on some days, the holdings and periods without one are
    left out and counted, never valued in part (Review Focus 3)."""
    bank = await make_account(name="Bank", balance_mode="transactions")
    await _post(
        run, SETUP, [P(bank.id, gbp.id, Decimal(100)), P(unassigned, gbp.id, Decimal(-100))]
    )
    # Before the first rate: a flow without a value.
    await _post(
        run,
        date(2026, 10, 5),
        [P(bank.id, gbp.id, Decimal(10)), P(unassigned, gbp.id, Decimal(-10))],
    )
    await _rates(
        session, gbp, usd, {date(2026, 10, 15): Decimal("1.25"), date(2026, 11, 1): Decimal("1.30")}
    )
    in_usd = await report_currency(session, "USD")

    flow = await cash_flow(session, START, END, "month", currency=in_usd)
    # October has no value at its start; November's is 110 GBP from 1.25 to 1.30.
    assert flow.missing_count == 2  # the flow, and the bank's GBP in October
    assert flow.income == Decimal("5.5")
    assert [(c.category, c.income) for c in flow.categories] == [("fx", Decimal("5.5"))]
    assert [(p.start, p.income) for p in flow.periods] == [
        (date(2026, 10, 1), ZERO),
        (date(2026, 11, 1), Decimal("5.5")),
    ]

    report = await income_report(session, START, END, "month", currency=in_usd)
    assert (report.total, report.missing_count) == (Decimal("5.5"), 2)
    assert [(g.account_name, g.instrument, g.category, g.amount) for g in report.gains] == [
        ("Bank", "GBP", "fx", Decimal("5.5"))
    ]
    whole = await holding_gains(session, START, END, None, (), currency_id=in_usd.id)
    assert (whole.gains, whole.missing_count) == ([], 1)


async def test_opening_balance_in_range_is_moved_in_kind(
    session, run, make_account, opening, gbp, usd, btc
) -> None:
    """A range starting before an account's history: its opening balance is moved in kind,
    not a gain; only the price's move after it is (Review Focus 4)."""
    wallet = await make_account(name="Cold wallet", subtype="wallet", balance_mode="transactions")
    await _prices(session, btc, usd, {BEFORE: Decimal(40000), date(2026, 11, 1): Decimal(44000)})
    await _rates(session, usd, gbp, {BEFORE: Decimal("0.8")})
    await _post(
        run,
        date(2026, 10, 10),
        [P(wallet.id, btc.id, Decimal("0.5")), P(opening, btc.id, Decimal("-0.5"))],
    )

    flow = await cash_flow(session, START, END, "month")
    assert flow.reconciliation == Reconciliation(Decimal(16000), ZERO, ZERO, ZERO)
    assert flow.income == Decimal(1600)
    assert [(p.start, p.income) for p in flow.periods] == [
        (date(2026, 10, 1), ZERO),
        (date(2026, 11, 1), Decimal(1600)),
    ]
    change = await _net_worth(session, END, (), gbp.id) - await _net_worth(
        session, BEFORE, (), gbp.id
    )
    assert change == _explained(flow) == Decimal(17600)


async def test_in_kind_move_to_hidden_account(
    session, run, make_account, unassigned, gbp, usd, btc
) -> None:
    """A coin moved in kind to an account left out of reports leaves at market value: moved
    in kind on the shown side, not a loss, and no flow (Review Focus 5)."""
    wallet = await make_account(name="Wallet", subtype="wallet", balance_mode="transactions")
    hidden = await make_account(name="Their wallet", subtype="wallet", balance_mode="transactions")
    await _prices(session, btc, usd, {SETUP: Decimal(40000)})
    await _rates(session, usd, gbp, {SETUP: Decimal("0.8")})
    await _post(run, SETUP, [P(wallet.id, btc.id, Decimal(1)), P(unassigned, btc.id, Decimal(-1))])
    await _post(
        run,
        date(2026, 10, 10),
        [P(wallet.id, btc.id, Decimal("-0.4")), P(hidden.id, btc.id, Decimal("0.4"))],
    )

    flow = await cash_flow(session, START, END, "month", [hidden.id])
    assert (flow.income, flow.spending, flow.missing_count) == (0, 0, 0)
    assert flow.reconciliation == Reconciliation(Decimal(-12800), ZERO, ZERO, ZERO)
    change = await _net_worth(session, END, [hidden.id], gbp.id) - await _net_worth(
        session, BEFORE, [hidden.id], gbp.id
    )
    assert change == _explained(flow) == Decimal(-12800)


async def test_negative_gain_lowers_income(
    session, run, make_account, unassigned, gbp, usd
) -> None:
    """Dollars losing value against the pound are a negative fx gain: income falls, and the
    category shows below zero."""
    bank = await make_account(name="Bank", balance_mode="transactions")
    await _rates(session, usd, gbp, {SETUP: Decimal("0.8"), date(2026, 10, 15): Decimal("0.7")})
    await _post(
        run, SETUP, [P(bank.id, usd.id, Decimal(100)), P(unassigned, usd.id, Decimal(-100))]
    )
    await _post(
        run,
        date(2026, 10, 5),
        [P(bank.id, gbp.id, Decimal(50)), P(unassigned, gbp.id, Decimal(-50))],
    )

    flow = await cash_flow(session, START, END, "month")
    assert (flow.income, flow.net) == (Decimal(40), Decimal(40))
    assert {c.category: (c.income, c.spending) for c in flow.categories}["fx"] == (
        Decimal(-10),
        ZERO,
    )
    assert flow.periods[0].income == Decimal(40)

    report = await income_report(session, START, END, "month")
    assert report.total == Decimal(40)
    assert report.gains == [IncomeGain(bank.id, "Bank", usd.id, "USD", "fx", Decimal(-10), ZERO)]
    assert (await income_report(session, START, END, category="fx")).entries == []
    assert (await income_report(session, START, END, category="salary")).gains == []
    other = await make_account(name="Other", balance_mode="transactions")
    assert (await income_report(session, START, END, account_id=other.id)).gains == []


async def test_income_fees_include_holdings_left_out(
    session, run, make_account, unassigned, usd, btc
) -> None:
    """The Income page's fees are every trade fee charged in the range, those of a holding
    left out for want of a value too; the account filter narrows them."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    exchange = await make_account(name="Exchange", subtype="wallet", balance_mode="transactions")
    unpriced = await run(
        create_instrument,
        kind="equity",
        symbol="NOPR",
        name="No Price Inc",
        decimals=4,
        quote_instrument_id=usd.id,
        identifiers=[],
    )
    await _prices(session, btc, usd, {BEFORE: Decimal(40000), date(2026, 11, 1): Decimal(42000)})
    for account, security, quantity, unit, fee in (
        (broker, unpriced, Decimal(10), Decimal(20), Decimal(5)),
        (exchange, btc, Decimal("0.1"), Decimal(40000), Decimal(3)),
    ):
        paid = quantity * unit
        await _post(
            run, SETUP, [P(account.id, usd.id, paid + fee), P(unassigned, usd.id, -paid - fee)]
        )
        await _post(
            run,
            date(2026, 10, 5),
            [
                P(account.id, security.id, quantity, cost_per_unit=unit, cost_instrument_id=usd.id),
                P(account.id, usd.id, -paid),
                P(account.id, usd.id, -fee, is_fee=True, memo="commission"),
                P(unassigned, usd.id, fee),
            ],
        )
    in_usd = await report_currency(session, "USD")

    report = await income_report(session, START, END, "month", currency=in_usd)
    assert report.missing_count == 1  # NOPR, without a price
    assert [(g.instrument, g.fees) for g in report.gains] == [("BTC", Decimal(3))]
    assert report.fees == Decimal(8)
    narrowed = await income_report(
        session, START, END, "month", account_id=broker.id, currency=in_usd
    )
    assert (narrowed.gains, narrowed.fees) == ([], Decimal(5))


@pytest.fixture
async def client(session: AsyncSession, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        Settings(
            database_url="postgresql+psycopg://unused@localhost/unused",
            auth_mode="dev",
            document_dir=tmp_path,
        )
    )
    use_session(app, session)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_income_gains_shape(client, session, run, make_account, unassigned, usd, btc) -> None:
    """GET /finance/income gives the gains, the trade fees and the reconciliation."""
    exchange = await make_account(name="Exchange", subtype="wallet", balance_mode="transactions")
    await _prices(session, btc, usd, {BEFORE: Decimal(40000), date(2026, 11, 1): Decimal(42000)})
    await _post(
        run, SETUP, [P(exchange.id, usd.id, Decimal(10000)), P(unassigned, usd.id, Decimal(-10000))]
    )
    await _post(
        run,
        date(2026, 10, 5),
        [
            P(
                exchange.id,
                btc.id,
                Decimal("0.1"),
                cost_per_unit=Decimal(40000),
                cost_instrument_id=usd.id,
            ),
            P(exchange.id, usd.id, Decimal(-4000)),
            P(exchange.id, usd.id, Decimal(-5), is_fee=True, memo="commission"),
            P(unassigned, usd.id, Decimal(5)),
        ],
    )

    params = {"start": START.isoformat(), "end": END.isoformat(), "currency": "USD"}
    body = (await client.get("/api/v1/finance/income", params=params)).json()

    [gain] = body["gains"]
    assert {k: v for k, v in gain.items() if k not in ("amount", "fees")} == {
        "account_id": str(exchange.id),
        "account_name": "Exchange",
        "instrument_id": str(btc.id),
        "instrument": "BTC",
        "category": "investment",
    }
    # 0.1 BTC from 40000 to 42000 dollars, less the commission.
    assert (Decimal(gain["amount"]), Decimal(gain["fees"])) == (Decimal(195), Decimal(5))
    assert Decimal(body["fees"]) == Decimal(5)
    assert Decimal(body["total"]) == Decimal(195)
    assert {k: Decimal(v) for k, v in body["reconciliation"].items()} == {
        "moved_in_kind": ZERO,
        "non_trade_coin_fees": ZERO,
        "unexplained": ZERO,
        "not_spending": ZERO,
    }
    flow = (await client.get("/api/v1/finance/cash-flow", params=params)).json()
    assert set(flow["reconciliation"]) == set(body["reconciliation"])
    assert (Decimal(flow["income"]), Decimal(flow["spending"])) == (Decimal(195), ZERO)


async def test_daily_buckets_cover_at_most_a_year(
    client, session, run, make_account, unassigned, gbp
) -> None:
    """A day bucket over more than MAX_DAILY_DAYS is refused (a 422), in every report with
    gains; a year of days, and weeks or months over ten years, are answered."""
    bank = await make_account(name="Bank", balance_mode="transactions")
    await _post(run, SETUP, [P(bank.id, gbp.id, Decimal(70)), P(unassigned, gbp.id, Decimal(-70))])
    year_end = START + timedelta(days=MAX_DAILY_DAYS - 1)
    too_long = year_end + timedelta(days=1)

    for path in ("cash-flow", "income"):
        url = f"/api/v1/finance/{path}"
        refused = await client.get(
            url, params={"start": START.isoformat(), "end": too_long.isoformat(), "bucket": "day"}
        )
        assert refused.status_code == 422, path
        assert refused.json()["detail"]["error"] == "invalid_input"
        assert "week or month" in refused.json()["detail"]["message"]
        year = {"start": START.isoformat(), "end": year_end.isoformat(), "bucket": "day"}
        assert (await client.get(url, params=year)).status_code == 200, path
    with pytest.raises(FinanceValidationError):
        await cash_flow(session, START, too_long, "day")
    with pytest.raises(FinanceValidationError):
        await income_report(session, START, too_long, "day")
    # The Spending page has no gains, so no such bound.
    spending = {"start": START.isoformat(), "end": too_long.isoformat(), "bucket": "day"}
    assert (await client.get("/api/v1/finance/spending", params=spending)).status_code == 200

    ten_years = START + timedelta(days=MAX_SERIES_DAYS - 1)
    for bucket in ("week", "month"):
        flow = await cash_flow(session, START, ten_years, bucket)
        assert flow.missing_count == 0
        report = await income_report(session, START, ten_years, bucket)
        assert report.total == flow.income


async def test_first_representable_day_is_refused(client) -> None:
    """A gain starts from the close of the day before the range, so a range starting on the
    first representable day is refused (a 422), never an overflow (a 500)."""
    for path in ("cash-flow", "income", "investments"):
        refused = await client.get(
            f"/api/v1/finance/{path}", params={"start": "0001-01-01", "end": "0001-01-31"}
        )
        assert refused.status_code == 422, path
        assert refused.json()["detail"]["error"] == "invalid_input"


# Ten years of weekly buckets over a ledger of 3,000 trades (spec §5): run with
# `pytest -m slow --durations=5 tests/finance/test_gain_reports.py`; CI skips it.
SLOW_END = date(2026, 11, 28)
SLOW_START = SLOW_END - timedelta(days=3652)


@pytest.fixture
async def ten_years(session, run, make_account, unassigned, gbp, usd, btc) -> None:
    exchange = await make_account(name="Exchange", subtype="wallet", balance_mode="transactions")
    months = [SLOW_START + timedelta(days=30 * n) for n in range(122)]
    await _prices(session, btc, usd, {d: Decimal(20000 + 300 * n) for n, d in enumerate(months)})
    await _rates(
        session,
        usd,
        gbp,
        {d: Decimal("0.75") + Decimal(n % 10) / 100 for n, d in enumerate(months)},
    )
    await _post(
        run,
        SLOW_START,
        [P(exchange.id, usd.id, Decimal(10_000_000)), P(unassigned, usd.id, Decimal(-10_000_000))],
    )
    q, unit = Decimal("0.001"), Decimal(30000)
    for n in range(3000):
        day = SLOW_START + timedelta(days=n * 3652 // 3000)
        if n % 3:  # two buys for every sale
            trade = [
                P(exchange.id, btc.id, q, cost_per_unit=unit, cost_instrument_id=usd.id),
                P(exchange.id, usd.id, -q * unit),
            ]
        else:
            trade = [
                P(exchange.id, btc.id, -q, price_per_unit=unit, price_instrument_id=usd.id),
                P(exchange.id, usd.id, q * unit),
            ]
        fee = [
            P(exchange.id, usd.id, Decimal("-0.5"), is_fee=True, memo="commission"),
            P(unassigned, usd.id, Decimal("0.5")),
        ]
        await _post(run, day, trade + fee)


@pytest.mark.slow
async def test_slow_weekly_buckets_over_ten_years(session, ten_years) -> None:
    """Prints how long the reports with gains take by week and by month over ten years,
    under the app's statement timeout. A day bucket covers at most MAX_DAILY_DAYS."""
    timed = {
        "cash flow, weekly": lambda: cash_flow(session, SLOW_START, SLOW_END, "week"),
        "income, weekly": lambda: income_report(session, SLOW_START, SLOW_END, "week"),
        "cash flow, monthly": lambda: cash_flow(session, SLOW_START, SLOW_END, "month"),
    }
    for label, call in timed.items():
        started = time.perf_counter()
        result = await call()
        print(f"{label} over 3653 days: {time.perf_counter() - started:.2f} s")
        assert result.missing_count == 0
