"""The investments report: each holding's quantity, average cost, value, gain since bought
and the range's gain and fees, and every sale in the range (investment returns design §4.5,
§4.8). Amounts, names and dates are invented."""

from collections.abc import AsyncIterator
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import httpx
import pytest
from hypothesis import given, settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from lararium.api.app import create_app
from lararium.config import Settings
from lararium.modules.finance.cost_pools import replay
from lararium.modules.finance.holding_events import HoldingKey, load_events
from lararium.modules.finance.income import income_report
from lararium.modules.finance.instruments import create_instrument
from lararium.modules.finance.investments import (
    InvestmentHolding,
    InvestmentsReport,
    investments_report,
)
from lararium.modules.finance.ledger import void_transaction
from lararium.modules.finance.report_currency import report_currency
from lararium.modules.finance.snapshots import record_snapshot
from lararium.modules.finance.system_accounts import get_or_create_system_account
from lararium.modules.finance.valuation import holdings_asof

from ..api.overrides import use_session
from .importing.staging_helpers import isolated_example
from .test_gain_reports import END, SETUP, START, P, _build, _post, _prices, _rates, at, ledgers

ZERO = Decimal(0)


def r12(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal(1).scaleb(-12), rounding=ROUND_HALF_UP)


@pytest.fixture
async def unassigned(run):
    return await run(get_or_create_system_account, "unassigned")


@pytest.fixture
async def opening(run):
    return await run(get_or_create_system_account, "opening_balances")


@pytest.fixture
async def acme(run, gbp):
    return await run(
        create_instrument,
        kind="equity",
        symbol="ACME",
        name="Acme plc",
        decimals=4,
        quote_instrument_id=gbp.id,
        identifiers=[],
    )


def _held(report: InvestmentsReport, account, instrument) -> InvestmentHolding:
    [found] = [
        h
        for h in report.holdings
        if h.account_id == account.id and h.instrument_id == instrument.id
    ]
    return found


async def _cash(run, account, money, amount, unassigned, day: date = SETUP) -> None:
    q = Decimal(amount)
    await _post(run, day, [P(account.id, money.id, q), P(unassigned, money.id, -q)])


async def _buy(run, account, security, quantity, unit, money, day: date, fee=None, hour=12):
    q, u = Decimal(quantity), Decimal(unit)
    legs = [
        P(account.id, security.id, q, cost_per_unit=u, cost_instrument_id=money.id),
        P(account.id, money.id, -q * u),
    ]
    return await _post(run, day, legs + await _fee(run, account, money, fee), hour=hour)


async def _sell(run, account, security, quantity, unit, money, day: date, fee=None):
    q, u = Decimal(quantity), Decimal(unit)
    legs = [
        P(account.id, security.id, -q, price_per_unit=u, price_instrument_id=money.id),
        P(account.id, money.id, q * u),
    ]
    return await _post(run, day, legs + await _fee(run, account, money, fee))


async def _fee(run, account, money, fee) -> list:
    """A commission paid from the account, in the trade's transaction."""
    if fee is None:
        return []
    unassigned = await run(get_or_create_system_account, "unassigned")
    return [
        P(account.id, money.id, -Decimal(fee), is_fee=True, memo="commission"),
        P(unassigned, money.id, Decimal(fee)),
    ]


def _range_gains(report: InvestmentsReport) -> dict:
    return {
        (h.account_id, h.instrument_id): (h.category, h.range_gain, h.range_fees)
        for h in report.holdings
        if h.range_gain or h.range_fees
    }


@settings(max_examples=10)
@given(scenario=ledgers())
async def test_range_gain_matches_income(
    session, run, make_account, unassigned, opening, gbp, usd, btc, scenario
) -> None:
    """Each holding's range gain is the Income page's gain for it, whatever the Income page's
    periods, a hybrid account's included, and they add up to the income report's gains and
    fees: one number, wherever it is shown. Every pool ends at the holding's quantity, a
    hybrid account's snapshots included."""
    async with isolated_example(session):
        excluded = await _build(
            session, run, make_account, unassigned, opening, gbp, usd, btc, scenario
        )
        report = await investments_report(session, START, END, excluded)
        income = await income_report(session, START, END, "month", excluded)
        assert _range_gains(report) == {
            (g.account_id, g.instrument_id): (g.category, g.amount, g.fees) for g in income.gains
        }
        gains = sum((g.amount for g in income.gains), ZERO)
        assert sum((h.range_gain or ZERO for h in report.holdings), ZERO) == gains
        assert report.total.range_gain == gains
        assert report.total.range_fees == income.fees
        assert report.missing_count == 0

        events = await load_events(session, SETUP, END, [], excluded, currency_id=gbp.id)
        pools, _ = replay(events.txns, gbp.id)
        held = await holdings_asof(session, END, excluded, currency_id=gbp.id)
        securities = {
            HoldingKey(h.account_id, h.instrument_id): h.quantity
            for h in held
            if h.instrument_id not in (gbp.id, usd.id)
        }
        assert {key: pool.quantity for key, pool in pools.items() if pool.quantity} == securities
        for h in report.holdings:
            if h.category == "investment":
                assert h.quantity == securities.get(HoldingKey(h.account_id, h.instrument_id), 0)


async def test_cost_and_since_bought(
    session, run, make_account, unassigned, opening, gbp, acme
) -> None:
    """Cost is the average-cost pool, fees in; since bought is value less cost, as a
    percentage of cost; unknown cost (an opening balance) is shown as such, and known figures
    are given for the known part. Money is listed with its fx gain only."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    isa = await make_account(name="ISA", subtype="broker", balance_mode="transactions")
    mixed = await make_account(name="Mixed", subtype="broker", balance_mode="transactions")
    await _prices(session, acme, gbp, {SETUP: Decimal(100), date(2026, 11, 1): Decimal(150)})
    await _cash(run, broker, gbp, 10000, unassigned)
    await _buy(run, broker, acme, 10, 100, gbp, SETUP, fee=2)
    await _buy(run, broker, acme, 10, 120, gbp, date(2026, 10, 10))
    await _post(run, SETUP, [P(isa.id, acme.id, Decimal(5)), P(opening, acme.id, Decimal(-5))])
    await _post(run, SETUP, [P(mixed.id, acme.id, Decimal(5)), P(opening, acme.id, Decimal(-5))])
    await _cash(run, mixed, gbp, 500, unassigned)
    await _buy(run, mixed, acme, 5, 100, gbp, SETUP, hour=13)

    report = await investments_report(session, START, END, ())
    assert report.currency == "GBP"
    assert report.missing_count == 0

    held = _held(report, broker, acme)
    assert (held.quantity, held.cost, held.unknown_quantity) == (20, Decimal(2202), ZERO)
    assert (held.value, held.gain_since_bought) == (Decimal(3000), Decimal(798))
    assert held.gain_since_bought_pct == r12(Decimal(798) / Decimal(2202) * 100)
    # 3000 at the end, less 1000 at the start, less the 1200 bought in the range.
    assert (held.range_gain, held.range_fees) == (Decimal(800), ZERO)
    assert (held.category, held.status, held.kind, held.symbol) == (
        "investment",
        "ok",
        "equity",
        "ACME",
    )

    unknown = _held(report, isa, acme)
    assert (unknown.quantity, unknown.unknown_quantity, unknown.value) == (5, 5, Decimal(750))
    assert (unknown.cost, unknown.gain_since_bought, unknown.gain_since_bought_pct) == (
        None,
        None,
        None,
    )

    # Half of unknown cost: the known half cost 500 and is worth 750.
    part = _held(report, mixed, acme)
    assert (part.quantity, part.unknown_quantity, part.cost) == (10, 5, Decimal(500))
    assert (part.value, part.gain_since_bought) == (Decimal(1500), Decimal(250))
    assert part.gain_since_bought_pct == Decimal(50)

    cash = _held(report, broker, gbp)
    assert (cash.category, cash.quantity, cash.range_gain) == ("fx", Decimal(7798), ZERO)
    assert (cash.cost, cash.value, cash.gain_since_bought, cash.gain_since_bought_pct) == (
        None,
        None,
        None,
        None,
    )


async def test_totals_add_up_for_the_known_part(
    session, run, make_account, unassigned, opening, gbp, acme
) -> None:
    """A total's value is all of its members' value; its cost, known value and since bought
    are the known part's, so known value less cost is since bought, and the members holding
    some quantity of unknown cost are counted. A holding without a value is in none of them
    (missing_count)."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    mixed = await make_account(name="Mixed", subtype="broker", balance_mode="transactions")
    isa = await make_account(name="ISA", subtype="broker", balance_mode="transactions")
    unpriced = await run(
        create_instrument,
        kind="equity",
        symbol="NOPR",
        name="No Price plc",
        decimals=4,
        quote_instrument_id=gbp.id,
        identifiers=[],
    )
    await _prices(session, acme, gbp, {SETUP: Decimal(100), date(2026, 11, 1): Decimal(150)})
    await _cash(run, broker, gbp, 2000, unassigned)
    await _buy(run, broker, acme, 10, 100, gbp, SETUP)
    await _buy(run, broker, unpriced, 2, 50, gbp, SETUP, hour=13)
    await _post(run, SETUP, [P(mixed.id, acme.id, Decimal(5)), P(opening, acme.id, Decimal(-5))])
    await _cash(run, mixed, gbp, 500, unassigned)
    await _buy(run, mixed, acme, 5, 100, gbp, SETUP, hour=13)
    await _post(run, SETUP, [P(isa.id, acme.id, Decimal(5)), P(opening, acme.id, Decimal(-5))])

    report = await investments_report(session, START, END, ())
    assert report.missing_count == 1  # NOPR, without a value
    sums = {
        g.name: (g.value, g.cost, g.known_value, g.gain_since_bought, g.unknown_cost_count)
        for g in report.groups
    }
    assert sums == {
        "Broker": (Decimal(1500), Decimal(1000), Decimal(1500), Decimal(500), 0),
        # Half of unknown cost: the known half cost 500 and is worth 750.
        "Mixed": (Decimal(1500), Decimal(500), Decimal(750), Decimal(250), 1),
        "ISA": (Decimal(750), ZERO, ZERO, ZERO, 1),
    }
    total = report.total
    assert (total.value, total.cost, total.known_value, total.gain_since_bought) == (
        Decimal(3750),
        Decimal(1500),
        Decimal(2250),
        Decimal(750),
    )
    assert total.unknown_cost_count == 2
    for totals in [*report.groups, total]:
        assert totals.known_value - totals.cost == totals.gain_since_bought


async def test_sales_in_range_only(session, run, make_account, unassigned, gbp, acme) -> None:
    """The pools are replayed from the ledger's first day, so a sale before the range sets
    the average; only the sales in the range are listed, newest first, and nothing after the
    range's end counts."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    await _prices(session, acme, gbp, {SETUP: Decimal(100)})
    await _cash(run, broker, gbp, 1000, unassigned, date(2026, 9, 1))
    await _buy(run, broker, acme, 10, 100, gbp, date(2026, 9, 1))
    await _sell(run, broker, acme, 2, 110, gbp, date(2026, 9, 25))
    october = await _sell(run, broker, acme, 3, 130, gbp, date(2026, 10, 15), fee=1)
    november = await _sell(run, broker, acme, 1, 140, gbp, date(2026, 11, 5))
    await _sell(run, broker, acme, 1, 150, gbp, date(2026, 12, 2))

    report = await investments_report(session, START, END, ())
    assert [
        (s.transaction_id, s.booking_date, s.quantity, s.proceeds, s.cost, s.realised, s.fees)
        for s in report.sales
    ] == [
        (november.id, date(2026, 11, 5), 1, Decimal(140), Decimal(100), Decimal(40), ZERO),
        (october.id, date(2026, 10, 15), 3, Decimal(390), Decimal(300), Decimal(89), Decimal(1)),
    ]
    [sale] = report.sales[:1]
    assert (sale.account_id, sale.account_name, sale.instrument_id, sale.symbol) == (
        broker.id,
        "Broker",
        acme.id,
        "ACME",
    )
    assert sale.unknown_share == 0
    held = _held(report, broker, acme)
    assert (held.quantity, held.cost) == (4, Decimal(400))


async def test_void_changes_nothing(session, run, make_account, unassigned, gbp, acme) -> None:
    """A voided buy inside the range changes no pool's cost or quantity, nor the sales: the
    report is the one of the same ledger without it (Review Focus 2)."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    await _prices(session, acme, gbp, {SETUP: Decimal(100), date(2026, 11, 1): Decimal(140)})
    await _cash(run, broker, gbp, 5000, unassigned)
    await _buy(run, broker, acme, 10, 100, gbp, SETUP)
    await _sell(run, broker, acme, 3, 130, gbp, date(2026, 10, 20))
    without = await investments_report(session, START, END, ())

    voided = await _buy(run, broker, acme, 5, 120, gbp, date(2026, 10, 10), fee=2)
    assert _held(await investments_report(session, START, END, ()), broker, acme).quantity == 12
    await run(void_transaction, voided.id)

    report = await investments_report(session, START, END, ())
    assert report == without
    held = _held(report, broker, acme)
    assert (held.quantity, held.cost) == (7, Decimal(700))
    assert [(s.quantity, s.cost, s.realised) for s in report.sales] == [
        (3, Decimal(300), Decimal(90))
    ]


async def test_hybrid_snapshot_adds_unknown_and_removes_at_average(
    session, run, make_account, unassigned, opening, usd, btc
) -> None:
    """A hybrid account's snapshot that adds quantity adds it of unknown cost; one that
    removes quantity takes average cost from the known and unknown parts in proportion, and
    is no sale."""
    added = await make_account(name="Added", subtype="wallet", balance_mode="hybrid")
    removed = await make_account(name="Removed", subtype="wallet", balance_mode="hybrid")
    await _prices(session, btc, usd, {SETUP: Decimal(30000), date(2026, 11, 1): Decimal(40000)})
    for account in (added, removed):
        await _cash(run, account, usd, 40000, unassigned)
        await _buy(run, account, btc, 1, 30000, usd, SETUP)
    # Removed also holds a coin of unknown cost: half its pool.
    await _post(run, SETUP, [P(removed.id, btc.id, Decimal(1)), P(opening, btc.id, Decimal(-1))])
    snapped = at(date(2026, 10, 10), 18)
    await run(
        record_snapshot,
        account_id=added.id,
        instrument_id=btc.id,
        quantity=Decimal("1.5"),
        as_of=snapped,
    )
    await run(
        record_snapshot,
        account_id=removed.id,
        instrument_id=btc.id,
        quantity=Decimal("1.5"),
        as_of=snapped,
    )

    in_usd = await report_currency(session, "USD")
    report = await investments_report(session, START, END, (), currency=in_usd)
    assert report.currency == "USD"

    more = _held(report, added, btc)
    assert (more.quantity, more.unknown_quantity, more.cost) == (
        Decimal("1.5"),
        Decimal("0.5"),
        Decimal(30000),
    )
    # The known coin, bought at 30000, is worth 40000.
    assert (more.value, more.gain_since_bought) == (Decimal(60000), Decimal(10000))

    less = _held(report, removed, btc)
    assert (less.quantity, less.unknown_quantity, less.cost) == (
        Decimal("1.5"),
        Decimal("0.75"),
        Decimal(22500),
    )
    assert report.sales == []


async def test_sale_after_snapshot(session, run, make_account, unassigned, usd, btc) -> None:
    """A snapshot is replayed on its day: a coin bought, a snapshot showing half a coin more,
    then a sale of all of it is one sale, a third of it of unknown cost."""
    wallet = await make_account(name="Wallet", subtype="wallet", balance_mode="hybrid")
    await _prices(session, btc, usd, {SETUP: Decimal(30000), date(2026, 10, 15): Decimal(40000)})
    await _cash(run, wallet, usd, 30000, unassigned)
    await _buy(run, wallet, btc, 1, 30000, usd, SETUP)
    await run(
        record_snapshot,
        account_id=wallet.id,
        instrument_id=btc.id,
        quantity=Decimal("1.5"),
        as_of=at(date(2026, 10, 10), 18),
    )
    sold = await _sell(run, wallet, btc, "1.5", 40000, usd, date(2026, 10, 15))

    in_usd = await report_currency(session, "USD")
    report = await investments_report(session, START, END, (), currency=in_usd)

    [sale] = report.sales
    assert (sale.transaction_id, sale.quantity, sale.proceeds, sale.cost) == (
        sold.id,
        Decimal("1.5"),
        Decimal(60000),
        Decimal(30000),
    )
    assert sale.unknown_share == r12(Decimal(1) / 3)
    assert sale.realised == Decimal(10000)  # two thirds of 60000, less 30000
    assert btc.id not in {h.instrument_id for h in report.holdings if h.quantity}


async def test_action_past_the_end_counts_to_the_end(
    session, run, make_account, unassigned, gbp, acme
) -> None:
    """An IBKR split whose rows are booked on both sides of the range's end: the pool at the
    end has only the rows booked by then, as the holding's quantity has."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    await _prices(session, acme, gbp, {SETUP: Decimal(100)})
    await _cash(run, broker, gbp, 1000, unassigned)
    await _buy(run, broker, acme, 10, 100, gbp, SETUP)
    after = END + timedelta(days=1)
    for day, quantity, row in ((END, -10, "7000001"), (after, 20, "7000002")):
        q = Decimal(quantity)
        posted = await _post(run, day, [P(broker.id, acme.id, q), P(unassigned, acme.id, -q)])
        await session.execute(
            text(
                "insert into finance.ibkr_corporate_actions"
                " (transaction_id, account_id, ibkr_transaction_id, action_id)"
                " values (:t, :a, :i, '900001')"
            ),
            {"t": posted.id, "a": broker.id, "i": row},
        )

    held = _held(await investments_report(session, START, END, ()), broker, acme)
    assert (held.quantity, held.cost, held.unknown_quantity) == (ZERO, ZERO, ZERO)
    held = _held(await investments_report(session, START, after, ()), broker, acme)
    assert (held.quantity, held.cost, held.unknown_quantity) == (20, Decimal(1000), ZERO)


async def test_group_by_kind(session, run, make_account, unassigned, gbp, usd, btc, acme) -> None:
    """Holdings add up by account or by instrument kind; the total is every holding's."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    wallet = await make_account(name="Wallet", subtype="wallet", balance_mode="transactions")
    await _prices(session, acme, gbp, {SETUP: Decimal(100), date(2026, 11, 1): Decimal(110)})
    await _prices(session, btc, usd, {SETUP: Decimal(30000), date(2026, 11, 1): Decimal(35000)})
    await _rates(session, usd, gbp, {SETUP: Decimal("0.8")})
    await _cash(run, broker, gbp, 2000, unassigned)
    await _buy(run, broker, acme, 10, 100, gbp, SETUP)
    await _cash(run, wallet, usd, 30000, unassigned)
    await _buy(run, wallet, btc, 1, 30000, usd, SETUP)

    by_kind = await investments_report(session, START, END, (), group_by="kind")
    assert by_kind.group_by == "kind"
    sums = {
        g.key: (g.name, g.cost, g.value, g.gain_since_bought, g.range_gain, g.range_fees)
        for g in by_kind.groups
    }
    assert sums == {
        "crypto": ("crypto", Decimal(24000), Decimal(28000), Decimal(4000), Decimal(4000), ZERO),
        "equity": ("equity", Decimal(1000), Decimal(1100), Decimal(100), Decimal(100), ZERO),
        "fiat": ("fiat", ZERO, ZERO, ZERO, ZERO, ZERO),
    }
    assert [g.key for g in by_kind.groups] == ["crypto", "equity", "fiat"]
    total = by_kind.total
    assert (total.cost, total.value, total.gain_since_bought, total.range_gain) == (
        Decimal(25000),
        Decimal(29100),
        Decimal(4100),
        Decimal(4100),
    )

    by_account = await investments_report(session, START, END, ())
    assert {(g.key, g.name, g.cost, g.range_gain) for g in by_account.groups} == {
        (str(broker.id), "Broker", Decimal(1000), Decimal(100)),
        (str(wallet.id), "Wallet", Decimal(24000), Decimal(4000)),
    }
    assert by_account.total == by_kind.total


async def test_snapshots_account_not_listed(
    session, run, make_account, unassigned, gbp, acme
) -> None:
    """An account in snapshots mode has no gain and no cost: it is not listed, nor in any
    group or the total."""
    broker = await make_account(name="Broker", subtype="broker", balance_mode="transactions")
    isa = await make_account(name="Stocks ISA", subtype="broker")  # snapshots mode
    await _prices(session, acme, gbp, {SETUP: Decimal(100), date(2026, 11, 1): Decimal(110)})
    await _cash(run, broker, gbp, 1000, unassigned)
    await _buy(run, broker, acme, 10, 100, gbp, SETUP)
    await run(
        record_snapshot,
        account_id=isa.id,
        instrument_id=acme.id,
        quantity=Decimal(50),
        as_of=at(SETUP, 18),
    )

    report = await investments_report(session, START, END, ())
    assert {h.account_id for h in report.holdings} == {broker.id}
    assert [g.name for g in report.groups] == ["Broker"]
    assert report.total.value == Decimal(1100)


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


async def test_investments_endpoint(client, session, run, make_account, unassigned, usd, btc):
    """GET /finance/investments gives the holdings, sales, groups and total in the currency
    asked for, as decimal strings; an unknown grouping is a 422."""
    wallet = await make_account(name="Wallet", subtype="wallet", balance_mode="transactions")
    await _prices(session, btc, usd, {SETUP: Decimal(30000), date(2026, 11, 1): Decimal(35000)})
    await _cash(run, wallet, usd, 40000, unassigned)
    await _buy(run, wallet, btc, 1, 30000, usd, SETUP, fee=10)
    sold = await _sell(run, wallet, btc, "0.25", 32000, usd, date(2026, 10, 12))

    params = {
        "start": START.isoformat(),
        "end": END.isoformat(),
        "currency": "USD",
        "group_by": "account",
    }
    response = await client.get("/api/v1/finance/investments", params=params)
    assert response.status_code == 200
    body = response.json()
    assert (body["start"], body["end"], body["currency"], body["group_by"]) == (
        START.isoformat(),
        END.isoformat(),
        "USD",
        "account",
    )
    assert body["missing_count"] == 0
    coin = next(h for h in body["holdings"] if h["symbol"] == "BTC")
    assert set(coin) == {
        "account_id",
        "account_name",
        "instrument_id",
        "symbol",
        "kind",
        "quantity",
        "cost",
        "unknown_quantity",
        "value",
        "gain_since_bought",
        "gain_since_bought_pct",
        "range_gain",
        "range_fees",
        "category",
        "status",
    }
    # 0.75 left of a coin that cost 30010: 22507.5, worth 26250.
    assert {k: coin[k] for k in ("account_id", "kind", "category", "status")} == {
        "account_id": str(wallet.id),
        "kind": "crypto",
        "category": "investment",
        "status": "ok",
    }
    assert Decimal(coin["quantity"]) == Decimal("0.75")
    assert Decimal(coin["cost"]) == Decimal("22507.5")
    assert Decimal(coin["value"]) == Decimal(26250)
    assert Decimal(coin["gain_since_bought"]) == Decimal("3742.5")
    cash = next(h for h in body["holdings"] if h["symbol"] == "USD")
    assert (cash["category"], cash["cost"], cash["value"]) == ("fx", None, None)

    [sale] = body["sales"]
    assert sale["transaction_id"] == str(sold.id)
    assert Decimal(sale["proceeds"]) == Decimal(8000)
    assert Decimal(sale["realised"]) == Decimal("497.5")
    assert Decimal(sale["unknown_share"]) == ZERO
    [group] = body["groups"]
    assert (group["key"], group["name"]) == (str(wallet.id), "Wallet")
    total = body["total"]
    assert Decimal(total["value"]) == Decimal(total["known_value"]) == Decimal(26250)
    assert Decimal(total["cost"]) == Decimal("22507.5")
    assert Decimal(total["gain_since_bought"]) == Decimal("3742.5")
    assert total["unknown_cost_count"] == 0

    defaults = await client.get("/api/v1/finance/investments")
    assert defaults.status_code == 200
    wrong = await client.get("/api/v1/finance/investments", params={"group_by": "colour"})
    assert wrong.status_code == 422
