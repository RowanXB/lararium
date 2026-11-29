"""Which postings are flows: the one definition `cashflow.flows` and the owner's known
categories both read (spending-page design §3.5).

A flow is a posting on an account outside the reports, negated, on a transaction that is
not wholly on the hidden side. Outside the reports is

- an income, expense or equity account (Opening balances excepted: where an account's
  history starts is not income), which is also where a connector puts the unknown side of
  what it reads (Unassigned);
- an account left out of reports (hidden), which counts as someone else's;
- In transit, on a side of a transfer to or from a hidden account (its own record, or the
  placeholder standing in for it): the money left for, or came from, the hidden account.
  A rejected transfer is no transfer.

A transaction is wholly on the hidden side, and so no flow at all, when it posts to a
hidden account and to no shown one (an asset or liability account, not hidden, not In
transit): a hidden account's own payment, or its side of a transfer. So is the settlement
of a transfer to or from a hidden account (its fee, or its conversion), which posts only to
In transit and Unassigned and goes with the transfer's accounts.

A trade fee's mirror is no flow, nor is the cash of a corporate action; a fee's mirror in a
corporate action stays one (investment returns design §4.2, §4.3).

The fragments are spliced into a raw `text()` query that binds `:excluded` (the hidden
accounts' ids), `:skipped` (Opening balances, or none) and `:in_transit`, and in which the
posting, its account, its instrument and its transaction are aliased `p`, `a`, `i` and `t`.
HIDDEN_LEGS_SQL is a common table expression to put after `with` (or a comma) before them.
`flow_bindparams` and `flow_params` bind the three, as every query using the fragments must.
"""

from collections.abc import Collection, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import BindParameter, bindparam
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from lararium.modules.finance.system_accounts import SystemAccountKey


def flow_bindparams() -> tuple[BindParameter[Any], ...]:
    """The types of the fragments' `:skipped`, `:excluded` and `:in_transit`."""
    uuids = ARRAY(PG_UUID(as_uuid=True))
    return (
        bindparam("skipped", type_=uuids),
        bindparam("excluded", type_=uuids),
        bindparam("in_transit", type_=PG_UUID(as_uuid=True)),
    )


def flow_params(
    system: Mapping[SystemAccountKey, UUID], excluded: Collection[UUID]
) -> dict[str, Any]:
    """The fragments' `:skipped` (Opening balances: where an account's history starts is not
    income), `:excluded` and `:in_transit`, from the system accounts' ids by key."""
    opening = system.get("opening_balances")
    return {
        "skipped": [] if opening is None else [opening],
        "excluded": list(excluded),
        "in_transit": system.get("in_transit"),
    }


# Each side of a transfer to or from a hidden account, with that hidden account: one per
# transaction, should it be a side of several, the first by id.
HIDDEN_LEGS_SQL = """
    hidden_legs as (
      select distinct on (leg.id) leg.id as transaction_id,
        case when tr.from_account_id = any(:excluded)
             then tr.from_account_id else tr.to_account_id end as hidden_id
      from finance.transfers tr
      cross join lateral unnest(array[tr.out_transaction_id, tr.in_transaction_id,
                                      tr.placeholder_transaction_id]) as leg(id)
      where tr.status <> 'rejected' and leg.id is not null
        and (tr.from_account_id = any(:excluded) or tr.to_account_id = any(:excluded))
      order by leg.id, 2
    )
"""

# The transaction `t` is a trade: it has a leg with a unit (a cost or a price per unit) on an
# instrument other than money. A currency conversion is none (investment returns design §4.3).
TRADE_SQL = """exists (
    select 1 from finance.postings tp
    join finance.instruments ti on ti.id = tp.instrument_id
    where tp.transaction_id = t.id and ti.kind <> 'fiat'
      and (tp.cost_per_unit is not null or tp.price_per_unit is not null)
)"""

# The types of a Trading 212 order fill that are corporate actions: every type but a trade
# and a share transfer in free of payment (FOP, FOP_CORRECTION), as trading212.records posts
# them (a test pins the two together).
TRADING212_CORPORATE_ACTION_FILLS = (
    "STOCK_SPLIT",
    "STOCK_DISTRIBUTION",
    "CUSTOM_STOCK_DISTRIBUTION",
    "EQUITY_RIGHTS",
    "SCRIP_STOCK_DIVIDENDS",
    "STOCK_DIVIDENDS",
    "STOCK_ACQUISITION",
    "CASH_AND_STOCK_ACQUISITION",
    "SPIN_OFF",
)

# The transaction `t` is a corporate action, as its source states (investment returns design
# §4.2): a row of IBKR's Corporate Actions section, or a Trading 212 fill of a corporate
# action's type. eToro, Binance and Bitcoin state none.
CORPORATE_ACTION_SQL = (
    """(
    exists (select 1 from finance.ibkr_corporate_actions ca where ca.transaction_id = t.id)
    or exists (
      select 1 from finance.trading212_orders o
      where o.transaction_id = t.id and o.fill_type in ("""
    + ", ".join(f"'{fill}'" for fill in TRADING212_CORPORATE_ACTION_FILLS)
    + """)
    )
)"""
)

# The posting `p` is the mirror of a fee of its transaction `t`. A connector writes each fee
# (`is_fee`) on the account and then, after the fees, one posting per instrument on Unassigned
# against their total (`_fees` in the ibkr and trading212 records, `fees` in binance's); other
# postings may follow, as IBKR's rounding does. So the mirror is the first posting after the
# fees in their instrument, on an account flows are on (income, expense or equity, as
# Unassigned is: one of the owner's own accounts holds money, it pays no fee), that is no fee
# and is minus their total.
FEE_MIRROR_SQL = """(
    not p.is_fee
    and exists (
      select 1 from finance.accounts ma
      where ma.id = p.account_id and ma.ledger_type in ('income', 'expense', 'equity')
    )
    and p.quantity = -(
      select coalesce(sum(fp.quantity), 0) from finance.postings fp
      where fp.transaction_id = t.id and fp.is_fee and fp.instrument_id = p.instrument_id
    )
    and not exists (
      select 1 from finance.postings fp
      where fp.transaction_id = t.id and fp.is_fee and fp.instrument_id = p.instrument_id
        and (fp.account_id = p.account_id or fp.position > p.position)
    )
    and not exists (
      select 1 from finance.postings mp
      join finance.accounts ma on ma.id = mp.account_id
      where mp.transaction_id = t.id and not mp.is_fee and mp.instrument_id = p.instrument_id
        and mp.quantity = p.quantity and mp.position < p.position
        and ma.ledger_type in ('income', 'expense', 'equity')
        and not exists (
          select 1 from finance.postings fp
          where fp.transaction_id = t.id and fp.is_fee and fp.instrument_id = p.instrument_id
            and (fp.account_id = mp.account_id or fp.position > mp.position)
        )
    )
)"""

# The posting `p` (on account `a`, in instrument `i`, of transaction `t`) is a flow's. Money
# counts, and another asset only when the source states its transaction is income of a kind
# (a reward and its reversal both count, as money does); a hidden instrument never does.
#
# Neither is the mirror of a trade fee: the fee is the trade's cost, charged to its holding's
# gain, not spending (§4.3). A conversion's fee, or a withdrawal's, is no trade fee and stays
# a flow. Nor is the cash of a corporate action, the departing security's proceeds, as a
# sale's would be (§4.2); a fee's mirror in a corporate action is no trade fee (the event has
# no leg with a unit), so it stays a flow.
FLOW_POSTING_SQL = (
    """(
    t.status <> 'void'
    and not i.hidden and p.quantity <> 0
    and (i.kind = 'fiat' or t.income_kind is not null)
    and (
      (a.ledger_type in ('income', 'expense', 'equity') and a.id <> all(:skipped))
      or a.id = any(:excluded)
      or (a.id = :in_transit
          and exists (select 1 from hidden_legs hl where hl.transaction_id = t.id))
    )
    and not (
      exists (
        select 1 from finance.postings hp
        where hp.transaction_id = t.id and hp.account_id = any(:excluded)
      )
      and not exists (
        select 1 from finance.postings sp
        join finance.accounts sa on sa.id = sp.account_id
        where sp.transaction_id = t.id and sa.ledger_type in ('asset', 'liability')
          and sa.id <> all(:excluded) and sa.id is distinct from :in_transit
      )
    )
    and not exists (
      select 1 from finance.transfers st
      where st.settlement_transaction_id = t.id
        and (st.from_account_id = any(:excluded) or st.to_account_id = any(:excluded))
    )
    and not ("""
    + TRADE_SQL
    + " and "
    + FEE_MIRROR_SQL
    + """)
    and not ("""
    + CORPORATE_ACTION_SQL
    + " and not "
    + FEE_MIRROR_SQL
    + """)
)"""
)

# Of a flow's posting: it is a move to or from a hidden account (on the hidden account, or
# on In transit, which is a flow's only when it crosses), not an ordinary flow. The source's
# include_in_spending and refund marks do not apply to a move.
MOVE_SQL = "(a.id = any(:excluded) or a.id is not distinct from :in_transit)"

# Of a move's posting: the hidden account it crossed to or from.
HIDDEN_ACCOUNT_SQL = """(case
    when a.id = any(:excluded) then a.id
    when a.id is not distinct from :in_transit
      then (select hl.hidden_id from hidden_legs hl where hl.transaction_id = t.id)
  end)"""
