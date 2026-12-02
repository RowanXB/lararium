"""Each connector that posts trade fees puts a trade's commission in the trade's own
transaction, beside the security leg with a unit, so it is a trade fee and no spending
(investment returns design §4.3). Each trade is posted by the connector's own normaliser from
its own test fixtures; one that puts the fee anywhere else fails here."""

from sqlalchemy import text

from lararium.modules.finance.cashflow import flows
from lararium.modules.finance.flow_postings import TRADE_SQL

from .binance.normalizing import list_pairs, normalize_rows
from .binance.syncing import binance_connection
from .binance.test_records_spot import _trade as binance_trade
from .ibkr.fixtures import RowSpec
from .ibkr.test_normalize_records import ETFA
from .ibkr.test_normalize_records import _connection as ibkr_connection
from .ibkr.test_normalize_records import _sync as ibkr_sync
from .trading212.fixtures import order_item
from .trading212.test_normalize import META, SUMMARY, Ledger
from .trading212.test_normalize import _connection as t212_connection


async def _assert_trade_fee(session, external_id: str) -> None:
    """The transaction's one fee posting sits in a trade, and the trade gives no flow."""
    rows = (
        await session.execute(
            text(
                f"select t.id, t.booking_date, {TRADE_SQL} as in_trade"
                " from finance.postings p"
                " join finance.transactions t on t.id = p.transaction_id"
                " where t.external_id = :e and t.status <> 'void' and p.is_fee"
            ),
            {"e": external_id},
        )
    ).all()
    assert [row.in_trade for row in rows] == [True]
    [(transaction_id, day, _)] = rows
    found = await flows(session, day, day, ())
    assert [f for f in found if f.transaction_id == transaction_id] == []


async def test_ibkr_commission_in_the_trade(session, run, tmp_path) -> None:
    connection = await ibkr_connection(run)
    row = RowSpec(
        "Trade",
        "U0000001",
        **ETFA,
        transactionID="9000001",
        quantity="10",
        tradePrice="100.00",
        proceeds="-1000.00",
        ibCommission="-1.25",
        ibCommissionCurrency="USD",
        buySell="BUY",
    )
    await ibkr_sync(session, connection, tmp_path, [row])
    await _assert_trade_fee(session, "trade:U0000001:9000001")


async def test_trading212_order_fee_in_the_fill(session, run) -> None:
    connection = await t212_connection(run)
    await Ledger(session, connection).normalize(SUMMARY, META, ("orders", order_item()))
    await _assert_trade_fee(session, "order:700001")


async def test_binance_spot_commission_in_the_trade(session, run) -> None:
    connection = await binance_connection(run)
    await list_pairs(run, connection, ("AAABBB", "AAA", "BBB"))
    buy = binance_trade(
        0,
        buyer=True,
        qty="2",
        price="3.00000000",
        quote_qty="6",
        commission="0.01",
        commissionAsset="CCC",
    )
    await normalize_rows(session, connection.id, ("my-trades", [buy]))
    await _assert_trade_fee(session, f"spot_trade:AAABBB:{buy['id']}")
