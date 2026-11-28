"""Finance valuation v2: v1's valuation and net-worth series in a currency given as a
parameter, with each holding's balance mode and the snapshot date its balance used.

v1_valuation_asof reads the reporting currency from core.settings; v2 takes it, so a report
can be asked for in any currency of the ledger (investment returns design §4.7). v1 stays as
it is, for BI and MCP.

Revision ID: 0051
Revises: 0050
Create Date: 2026-11-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0051"
down_revision: str | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    # Each asset and liability holding on p_day, valued in p_currency: v1_valuation_asof with
    # the currency as a parameter, plus the account's balance mode and the snapshot date.
    """
    CREATE FUNCTION finance.v2_valuation_asof(p_day date, p_currency uuid)
    RETURNS TABLE (
      account_id uuid,
      account_name text,
      instrument_id uuid,
      symbol text,
      quantity numeric,
      unit_price numeric,
      price_currency_id uuid,
      fx_rate numeric,
      value numeric,
      status text,
      balance_mode text,
      snapshot_date date
    )
    LANGUAGE sql STABLE AS $$
      WITH priced AS (
        SELECT b.account_id, a.name AS account_name, b.instrument_id, i.symbol, b.quantity,
          pr.unit_price, pr.price_currency_id,
          finance.v1_fx_rate(pr.price_currency_id, p_currency, p_day) AS fx_rate,
          a.balance_mode, b.snapshot_date
        FROM finance.v1_balances_asof(p_day) b
        JOIN finance.accounts a ON a.id = b.account_id
        JOIN finance.instruments i ON i.id = b.instrument_id
        LEFT JOIN LATERAL (
          SELECT 1::numeric AS unit_price, i.id AS price_currency_id
          WHERE i.kind = 'fiat'
          UNION ALL
          (SELECT p.price, p.quote_instrument_id
           FROM finance.prices p
           WHERE i.kind <> 'fiat' AND p.instrument_id = i.id AND p.as_of_date <= p_day
           ORDER BY p.as_of_date DESC, (p.source = 'manual') DESC, p.recorded_at DESC
           LIMIT 1)
        ) pr ON true
        WHERE a.ledger_type IN ('asset', 'liability') AND NOT i.hidden AND b.quantity <> 0
      )
      SELECT priced.account_id, priced.account_name, priced.instrument_id, priced.symbol,
        priced.quantity, priced.unit_price, priced.price_currency_id, priced.fx_rate,
        CASE WHEN priced.unit_price IS NOT NULL AND priced.fx_rate IS NOT NULL
          THEN priced.quantity * priced.unit_price * priced.fx_rate
        END,
        CASE
          WHEN priced.unit_price IS NULL THEN 'missing_price'
          WHEN priced.fx_rate IS NULL THEN 'missing_fx'
          ELSE 'ok'
        END,
        priced.balance_mode::text, priced.snapshot_date
      FROM priced
    $$
    """,
    # One row per day: the sum of that day's valued holdings and the count of unvalued ones.
    """
    CREATE FUNCTION finance.v2_net_worth_series(p_start date, p_end date, p_currency uuid)
    RETURNS TABLE (day date, value numeric, missing_count int)
    LANGUAGE sql STABLE AS $$
      SELECT d.day,
        coalesce(sum(v.value) FILTER (WHERE v.status = 'ok'), 0),
        (count(*) FILTER (WHERE v.status <> 'ok'))::int
      FROM (SELECT p_start + n AS day FROM generate_series(0, p_end - p_start) AS n) d
      LEFT JOIN LATERAL finance.v2_valuation_asof(d.day, p_currency) v ON true
      GROUP BY d.day
      ORDER BY d.day
    $$
    """,
]

DOWNGRADE = [
    "DROP FUNCTION finance.v2_net_worth_series(date, date, uuid)",
    "DROP FUNCTION finance.v2_valuation_asof(date, uuid)",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
