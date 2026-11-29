# Investment Returns, FX Gains and a Currency Switch: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Count what holdings gain or lose (mark-to-market, `investment` and `fx`) as income, show an investment view with average cost and realised sales, and let every report be computed in a currency the owner picks.

**Architecture:** Nothing new is stored. A v2 valuation SQL function takes the currency as a parameter. A loader reads each holding's postings with their market unit values and the holdings' values at period boundaries. Two pure Python modules compute period gains with a reconciliation (`gains.py`) and average-cost pools with sales (`cost_pools.py`). The cash-flow, income, spending and new investments reports call them. `flow_postings.py` stays the one definition of a flow; it now leaves out trade fees and IBKR corporate-action cash.

**Tech Stack:** Python 3.13, FastAPI, SQLAlchemy (async, raw `text()` SQL), Postgres 18, Alembic, pytest + Hypothesis, React 19 + TanStack Query/Router, Vitest, hey-api generated client.

**Spec:** `docs/superpowers/specs/2026-11-28-investment-returns-design.md` (the spec). Section numbers below (§4.2 …) are the spec's.

## Global Constraints

- Migration `0051` (main's highest is `0050`). Draft PR #49 holds `0051`–`0058`; whichever lands second renumbers.
- `v1_*` SQL functions are not changed (BI and MCP call them).
- Amounts are `Decimal`, never float; report amounts are rounded once to `cashflow._PLACES` (12) places, as flows are.
- Ranges are bounded by `valuation.require_series_range` as today.
- Reserved category keys: `investment`, `fx` (beside `uncategorised`).
- Repo documents, tests and commit messages use invented amounts, names and dates (the repo is public).
- Docs are English. Only `README.md` also has `README.zh-CN.md`, and both change together.
- Container tests run on the remote host: `cd backend && DOCKER_HOST=ssh://docker-test uv run --locked pytest -q <path>`. Locally run each task's focused tests plus `make backend-static` (lint + pyright); CI runs the full suite.
- Web: `cd web && pnpm test --run <file>` and `pnpm typecheck`; `make openapi` regenerates `web/openapi.json` and `web/src/api` after any API change, and both are committed.
- Commits are signed (`git commit -S`), stage explicit paths only (never `git add -A`), title `<type>: <summary>`.
- `hidden_accounts`, the `excluded` set and In transit are handled exactly as `valuation.py` and `flow_postings.py` handle them today.

## Review Focus

1. **A closed account** (closed mid-range with a zero balance) must show no gain and no unexplained change. `v1_balances_asof` drops it after `closed_on`. Test in Task 6: `test_closed_account_no_gain`.
2. **A voided transaction** inside the range must change nothing: not contributions, not pools, not sales. Tests in Task 4 (`test_void_ignored`) and Task 7 (`test_void_not_replayed`).
3. **A report currency with a missing rate on some days** (a ledger currency the ECB has not published for that day) must count those holdings and periods in `missing_count`, never fail with a 500 or give a partial gain. Test in Task 6: `test_missing_fx_in_chosen_currency`.
4. **A range that starts before an account's first posting**, with an opening balance inside the range, puts the opening balance under `moved_in_kind`, not under gain. Test in Task 6: `test_opening_balance_in_range_is_moved_in_kind`.
5. **A security moved in kind to a hidden account** is a departure at market value on the shown side: `moved_in_kind`, not a loss. Test in Task 6: `test_in_kind_move_to_hidden_account`.

---

### Task 1: Report currency, v2 valuation, currency on net worth and holdings

**Files:**
- Create: `backend/src/lararium/modules/finance/report_currency.py`
- Create: `backend/migrations/versions/0051_finance_valuation_v2.py`
- Modify: `backend/src/lararium/modules/finance/valuation.py`
- Modify: `backend/src/lararium/modules/finance/api.py` (`get_holdings`, `get_net_worth`)
- Test: `backend/tests/finance/test_report_currency.py`, `backend/tests/finance/test_valuation.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class ReportCurrency: id: UUID; code: str`
  - `async def report_currency(session: AsyncSession, code: str | None) -> ReportCurrency`
    - `None` means the setting `finance.reporting_currency`.
    - A code that is not a fiat instrument's ISO 4217 identifier raises `errors.NotACurrencyError(code)` (already a 422).
    - The code is normalised with `instruments.normalize_identifier("iso4217", …)`.
  - SQL `finance.v2_valuation_asof(p_day date, p_currency uuid)` returns v1's ten columns in v1's order, plus `balance_mode text` and `snapshot_date date` (from `v1_balances_asof`).
  - SQL `finance.v2_net_worth_series(p_start date, p_end date, p_currency uuid)`, as v1's over v2.
  - `holdings_asof(session, day, excluded=(), *, currency_id: UUID) -> list[HoldingRow]`
  - `net_worth_series(session, start, end, excluded=(), *, currency_id: UUID) -> list[NetWorthPoint]`
  - `holdings_on_days(session, days: Sequence[date], excluded, *, currency_id) -> dict[date, list[HoldingRow]]`: one query over the days (`unnest` of a date array, lateral `_SHOWN_HOLDINGS`).
  - `HoldingRow` gains `balance_mode: str` and `snapshot_date: date | None`.
  - `UNIT_VALUE_LATERAL: str`, a SQL fragment giving `unit_value` for an instrument `i` on a day expression. It is the lateral price pick from cashflow's `valuations` CTE times `finance.v1_fx_rate(…, :currency, day)`, moved here so the flows (Task 2) and the loader (Task 4) share it.

- [ ] **Step 1: Write the failing tests**
  - `test_report_currency.py`:
    - `test_default_is_setting`: no code gives the setting's currency.
    - `test_code_is_normalised`: `"usd"` gives code `"USD"`.
    - `test_unknown_code_raises`: `"XYZ"` raises `NotACurrencyError`.
    - `test_non_fiat_raises`: a crypto symbol raises `NotACurrencyError`.
  - `test_valuation.py`:
    - `test_v2_matches_v1_in_setting_currency`: for a ledger with GBP cash, USD cash and BTC, `v2_valuation_asof(day, gbp)` equals `v1_valuation_asof(day)` on the shared columns.
    - `test_v2_in_usd`: GBP 100 at a GBP→USD rate of 1.25 values at `125`.
    - `test_holdings_asof_currency`: the same through `holdings_asof(..., currency_id=usd.id)`.
    - `test_holdings_on_days_matches_asof`: per day, equals `holdings_asof` (with an excluded account too).
  - API test `test_net_worth_currency_param`: `GET /finance/net-worth?currency=USD` is in USD, and `?currency=XYZ` is 422.
- [ ] **Step 2: Run them and see them fail** (`DOCKER_HOST=ssh://docker-test uv run --locked pytest -q tests/finance/test_report_currency.py tests/finance/test_valuation.py`): import errors and missing functions.
- [ ] **Step 3: Write migration 0051.** Copy v1's bodies with `p_currency` in place of the `reporting` CTE. The downgrade drops both functions.
- [ ] **Step 4: Implement `report_currency.py` and the valuation changes.**
  - `_SHOWN_HOLDINGS` selects from `v2_valuation_asof({day}, :currency)` and uses `:currency` for In transit's rate.
  - The no-excluded branch goes through the same SQL with an empty `excluded` array.
  - Every caller of `holdings_asof`/`net_worth_series` passes `currency_id` (`grep -rn "holdings_asof\|net_worth_series" backend/src backend/tests`).
  - `get_holdings` and `get_net_worth` take `currency: str | None = None` and resolve it with `report_currency`.
- [ ] **Step 5: Run the tests** and see them pass. Run `make backend-static`.
- [ ] **Step 6: Commit** `feat: value net worth and holdings in a requested currency (v2 valuation)`.

### Task 2: Flows in a currency, without trade fees or corporate-action cash

**Files:**
- Modify: `backend/src/lararium/modules/finance/flow_postings.py`, `cashflow.py`, `income.py`, `spending.py`, `owner_categories.py` (callers of `flows`), `api.py` (`get_cash_flow`, `get_income`, `get_spending`), `schemas.py`
- Test: `backend/tests/finance/test_cashflow.py`, `test_income.py`, `test_spending.py`, `backend/tests/finance/test_trade_fee_fixtures.py` (create)

**Interfaces:**
- Consumes: `ReportCurrency`, `report_currency`, `UNIT_VALUE_LATERAL` (Task 1).
- Produces:
  - `flows(session, start, end, excluded, *, currency_id: UUID) -> list[Flow]`. The `_REPORTING` CTE is gone; `:currency` is a bind parameter.
  - `cash_flow(..., *, currency: ReportCurrency)`, `income_report(..., *, currency: ReportCurrency)`, `spending_report(..., *, currency: ReportCurrency)`. Each result gains `currency: str` (the code), and so does its `…Out` schema.
  - SQL fragments in `flow_postings.py`:
    - `TRADE_SQL`: transaction `t` has a posting on a non-fiat instrument with `cost_per_unit` or `price_per_unit` not null.
    - `FLOW_POSTING_SQL` also requires:
      - `not (TRADE_SQL and not p.is_fee and exists (an is_fee posting of t in p.instrument_id on another account))`, the Unassigned side of a trade fee (§4.3);
      - `not exists (select 1 from finance.ibkr_corporate_actions ca where ca.transaction_id = t.id)` (§4.2: the event's cash is no flow).
  - `/finance/cash-flow`, `/finance/income` and `/finance/spending` take `currency: str | None = None`.

- [ ] **Step 1: Write the failing tests**
  - `test_cashflow.py`:
    - `test_trade_fee_not_spending`: an IBKR-shaped trade has +10 shares with `cost_per_unit` 100 USD, −1000 USD cash, −1 USD `is_fee` and +1 USD on Unassigned. `cash_flow(...).spending == 0` and `flows(...) == []`.
    - `test_fx_conversion_fee_still_spending`: a conversion transaction with an `is_fee` posting and no security leg keeps its fee as spending.
    - `test_corporate_action_cash_no_flow`: a transaction linked from `finance.ibkr_corporate_actions` with cash proceeds gives no flow.
    - `test_cash_flow_in_usd`: a GBP 100 spending at GBP→USD 1.25 is `125` with `currency="USD"`.
  - `test_income.py` / `test_spending.py`: `test_report_currency_field` (the result's `currency` is the requested code).
  - `test_trade_fee_fixtures.py`: for each connector that posts trade fees, one synthetic trade built with its own test fixtures has its commission's `is_fee` posting in the same transaction as the security leg with a unit (§4.3). The connectors are IBKR (`tests/finance/ibkr/fixtures.py`), Trading 212 and Binance spot. A connector whose trade fixture puts the fee elsewhere fails.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
  - Check the Trading 212, eToro, Binance and Bitcoin documentation for a corporate-action record those connectors post (spec §4.2). Add nothing unless one exists, and record the finding for Task 12.
  - In `cashflow._FLOWS`, the `valuations` CTE uses `UNIT_VALUE_LATERAL`.
  - `known_owner_categories` (which reads `FLOW_POSTING_SQL`) binds nothing new.
  - The API routes resolve `currency` and pass it on.
- [ ] **Step 4: Run** the focused files plus the whole `tests/finance/test_cashflow.py test_income.py test_spending.py test_owner_categories.py`. Then `make backend-static`.
- [ ] **Step 5: Commit** `feat: report cash flow in a requested currency; trade fees and corporate-action cash are no flows`.

### Task 3: Reserve the `investment` and `fx` categories

**Files:**
- Modify: `backend/src/lararium/modules/finance/owner_categories.py`
- Test: `backend/tests/finance/test_owner_categories.py`

**Interfaces:**
- Produces: `RESERVED_CATEGORIES = frozenset({UNCATEGORISED, "investment", "fx"})`. `normalise_category` refuses each with a `FinanceValidationError` naming why: "investment" and "fx" are the report's own categories for gains.

- [ ] **Step 1: Write the failing test** `test_reserved_gain_categories`: setting `"Investment"` or `"FX"` (any case and spacing that normalises to them) raises.
- [ ] **Step 2: Run it and see it fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `tests/finance/test_owner_categories.py` and see it pass.
- [ ] **Step 5: Commit** `feat: reserve the investment and fx categories`.

### Task 4: The holding-events loader

**Files:**
- Create: `backend/src/lararium/modules/finance/holding_events.py`
- Test: `backend/tests/finance/test_holding_events.py`

**Interfaces:**
- Consumes: `UNIT_VALUE_LATERAL`, `holdings_on_days` (Task 1), the `flow_postings` fragments (Task 2).
- Produces:

```python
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
    unit: Decimal | None              # cost_per_unit, else price_per_unit
    unit_instrument_id: UUID | None
    unit_is_cost: bool
    is_fee: bool
    market: Decimal | None            # one unit of instrument_id in the report currency, on the day
    unit_market: Decimal | None       # one unit of unit_instrument_id, on the day

@dataclass(frozen=True)
class Txn:
    id: UUID
    day: date
    occurred_at: datetime
    income_kind: str | None
    include_in_spending: bool | None
    corporate_action: str | None      # IBKR actionID; rows of one action are merged into one Txn
    legs: tuple[Leg, ...]

@dataclass(frozen=True)
class HoldingKey:
    account_id: UUID
    instrument_id: UUID

@dataclass(frozen=True)
class Boundary:                        # a holding's value at the end of a day
    quantity: Decimal
    value: Decimal | None
    balance_mode: str
    snapshot_date: date | None

@dataclass(frozen=True)
class HoldingInfo:
    account_name: str
    symbol: str
    kind: str                          # instrument kind
    balance_mode: str

@dataclass(frozen=True)
class Events:
    txns: list[Txn]                    # booking order: day, occurred_at, id
    boundaries: dict[date, dict[HoldingKey, Boundary]]
    holdings: dict[HoldingKey, HoldingInfo]
    report_currency_id: UUID

async def load_events(session, first: date, last: date, boundary_days: Sequence[date],
                      excluded: Collection[UUID], *, currency_id: UUID) -> Events
```

- Txns are the non-void transactions booked in `first..last` with at least one posting on a `holding` or `snapshots` side, with every posting of each as legs.
- A merged corporate-action Txn takes the earliest row's day and id.
- A hidden instrument's postings are left out, as valuation leaves them out.

- [ ] **Step 1: Write the failing tests**
  - `test_trade_legs_and_market`: a buy gives one Txn with three legs, each with its `side`, `unit`, `market` and `unit_market`.
  - `test_sides`: a posting on Unassigned is `outside`, on Opening balances `opening`, on an excluded account `hidden`, on a snapshots account `snapshots`, on In transit `holding`.
  - `test_corporate_action_rows_merge`: two transactions with one `action_id` in `ibkr_corporate_actions` become one Txn.
  - `test_void_ignored`.
  - `test_boundaries_match_holdings_on_days`.
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.** Use one SQL for legs (joining `finance.ibkr_corporate_actions` for `action_id`, and `UNIT_VALUE_LATERAL` twice, for the instrument and for the unit instrument), then group in Python. The boundaries come from `holdings_on_days`.
- [ ] **Step 4: Run and see them pass**; `make backend-static`.
- [ ] **Step 5: Commit** `feat: load holdings' postings and boundary values for gains`.

### Task 5: The gains engine (pure)

**Files:**
- Create: `backend/src/lararium/modules/finance/gains.py`
- Test: `backend/tests/finance/test_gains.py` (no database: Txns and Boundaries are built in the test)

**Interfaces:**
- Consumes: `Events`, `Txn`, `Leg`, `HoldingKey`, `Boundary` (Task 4).
- Produces:

```python
Category = Literal["investment", "fx"]

def leg_values(txn: Txn, report_currency_id: UUID) -> dict[int, Decimal | None]
# position -> the leg's value in the report currency (its contribution), per §4.2

def fee_shares(txn: Txn, values: dict[int, Decimal | None]) -> dict[int, Decimal]
# position of each traded leg -> the trade fees charged to it (positive); used by cost_pools

@dataclass(frozen=True)
class HoldingGain:
    key: HoldingKey
    period: date
    category: Category
    amount: Decimal                    # fees already taken off
    fees: Decimal                      # the trade fees charged to it, positive

@dataclass(frozen=True)
class Reconciliation:
    moved_in_kind: Decimal
    non_trade_coin_fees: Decimal       # negative
    unexplained: Decimal
    not_spending: Decimal              # filled by the reports from flows (Task 6), 0 here

@dataclass(frozen=True)
class Gains:
    gains: list[HoldingGain]           # non-zero only, by period then key
    reconciliation: Reconciliation
    missing_count: int                 # holding-periods left out

def compute_gains(events: Events, periods: Sequence[tuple[date, date]]) -> Gains
```

Rules the engine follows (the spec decides them; listed here so the tests have names):

- **`leg_values`**:
  - A "swap" is a Txn whose non-fee legs on `holding`/`snapshots` sides are in two or more instruments, a corporate-action Txn among them. Only those legs take part: the mirror postings a source puts on Unassigned (IBKR's corporate actions) are not legs of the swap. Its non-fee legs are valued in §4.2's order: report-currency legs at quantity; legs with a unit at `quantity × unit × unit_market`; if any leg is still unvalued, departing unvalued legs at `quantity × market`; the arriving unvalued legs take `−sum` shared by `quantity × market`. If any `market` needed is None, the leg's value is None.
  - A corporate-action Txn on one instrument: its security legs are 0.
  - Every other leg is `quantity × market` (money: `market` is its FX).
  - Fee legs (`is_fee`) are always `quantity × market`.
- **Trade fee** (§4.3): in a Txn that is a trade (a non-fiat leg with a unit), each `is_fee` leg's value is charged to the non-fiat legs with a unit on holding sides, shared by `|leg value|`. The rounding remainder goes to the last.
- **Per holding and period**, for holdings in `transactions`/`hybrid` mode:
  - `drift_qty = qty(e) − qty(s−1) − Σ leg quantities`, valued at the end boundary's `value/quantity`, or 0 when `drift_qty` is 0;
  - `gain = value(e) − value(s−1) − Σ leg values − drift_value − fees_charged`.
  - `drift_value` is added to `unexplained`. A snapshot day within the period is not looked up separately: the end boundary's unit value is used (my call, a simplification of §4.2's "snapshot's day").
- **Snapshots-mode holdings**: no gain; `value(e) − value(s−1) − Σ leg values` goes to `unexplained`.
- **Reconciliation per leg** on a holding/snapshots side, not in a swap, not a trade fee:
  - if the Txn has an `outside` or `hidden` fiat leg, or `income_kind` → nothing (it is a flow);
  - else if the leg is non-fiat and `is_fee` → `non_trade_coin_fees`;
  - else if its counterpart is `opening`, `outside` or `hidden` → `moved_in_kind`;
  - legs between two holding sides cancel and count nowhere.
- **Missing**: a holding-period with a None value at either boundary, or a None leg value, gets no gain. It adds 1 to `missing_count`, and its parts are left out too.
- **Category**: `fx` for a fiat holding, `investment` otherwise. A fiat holding in the report currency always yields 0 and is dropped.

- [ ] **Step 1: Write the failing tests** (Hypothesis where marked, `@settings(max_examples=200)`):
  - `test_buy_at_market_no_gain` (property): a buy at the day's market price with no price move gives gain 0 apart from `−fee` on the security.
  - `test_sell_at_market_realises_nothing_extra` (property).
  - `test_split_no_gain`: a corporate action on one instrument, quantity ×2 at a halved price.
  - `test_merger_legs_cancel`: two instruments and cash, one action; total contributions 0.
  - `test_reward_counted_once`: a BTC reward Txn (`income_kind` "reward"), contribution `= qty × market`; with no price move, gain 0.
  - `test_own_transfer_in_kind_cancels`: A → In transit → B; the sum of gains is 0.
  - `test_spread_lands_on_foreign_currency`: GBP→USD at a dealer rate below the reference; the loss is `fx` on USD, and GBP (the report currency) has none.
  - `test_binance_quote_coin_takes_base_value`: BTC bought with USDT without a unit on the USDT leg; the USDT leg is valued at what BTC cost.
  - `test_fee_charged_to_traded_holding`: a commission paid in USD cash; the USD holding's gain is unchanged, and the share's gain falls by the fee.
  - `test_bnb_fee_not_bnb_loss`.
  - `test_hybrid_drift_is_unexplained`.
  - `test_snapshots_account_unexplained_only`.
  - `test_periods_add_up` (property): random Txns and prices over three months; the sum of monthly gains equals one whole-range period's gains, per holding.
  - `test_currency_rate_one_invariant` (property): with every `market` of fiat = 1, valuing in GBP or USD gives the same gains.
  - `test_missing_price_counts`.
- [ ] **Step 2: Run them and see them fail** (`uv run --locked pytest -q tests/finance/test_gains.py`; no containers needed).
- [ ] **Step 3: Implement `leg_values` and `compute_gains`**, rounding each amount to `cashflow._PLACES`.
- [ ] **Step 4: Run and see them pass**; `make backend-static`.
- [ ] **Step 5: Commit** `feat: compute mark-to-market gains per holding and period`.

### Task 6: Gains in the cash-flow and income reports

**Files:**
- Modify: `backend/src/lararium/modules/finance/gains.py` (async wrapper), `cashflow.py`, `income.py`, `schemas.py`, `api.py`
- Test: `backend/tests/finance/test_gain_reports.py` (create)

**Interfaces:**
- Consumes: `load_events`, `compute_gains`, `Reconciliation` (Tasks 4 and 5); `periods_of`, `period_start`.
- Produces:
  - `async def holding_gains(session, start, end, bucket: Bucket | None, excluded, *, currency_id) -> Gains`. `None` means one period for the whole range. The boundary days are each period's start − 1 and its end.
  - `CashFlow` gains `reconciliation: Reconciliation` (with `not_spending` = the sum, as a positive figure, of the negative flows the source marks `include_in_spending` false). `income` and `periods[].income` include gains. `categories` gain `CategoryTotal("investment" | "fx", income=Σgain, spending=0)`.
  - `IncomeReport` gains:
    - `gains: list[IncomeGain]`, where `IncomeGain(account_id, account_name, instrument_id, instrument, category, amount, fees)`, one per holding and category over the range, non-zero, largest absolute first;
    - `fees: Decimal`, all trade fees charged in the range;
    - `reconciliation: Reconciliation`.
  - `total`, `periods` and `categories` include gains. `account_id` narrows `gains` too. `category` narrows `gains` as it narrows entries: only `investment`/`fx` show any.
  - A separate `gains` list rather than rows in `entries` (my call): entries carry transaction ids for the category picker, and a gain has none (§4.4: "the bulk category picker skips them").
  - `CashFlowOut`, `IncomeOut` and their sub-schemas mirror the new fields.

- [ ] **Step 1: Write the failing tests** (database, Hypothesis `max_examples=25` with `isolated_example` as `test_income.py` uses):
  - `test_identity_with_net_worth` (property): the strategy generates, over two months:
    - GBP and USD cash and a BTC holding with daily prices and rates;
    - spending, income, trades with fees, a GBP→USD conversion, an own transfer, a coin reward, an arrival in kind from Unassigned, a non-trade BTC fee, an opening balance, a move to a hidden account, an outflow marked not spending, and a hybrid snapshot.
    It asserts `nw(end) − nw(start−1) == cf.net + moved_in_kind + non_trade_coin_fees + unexplained − not_spending`, exactly at 12 places.
  - `test_income_page_agrees_with_overview` (property): income total + hidden moved-in = cash-flow income (income-categories goal 7, now with gains).
  - `test_closed_account_no_gain`, `test_missing_fx_in_chosen_currency`, `test_opening_balance_in_range_is_moved_in_kind`, `test_in_kind_move_to_hidden_account` (Review Focus 1, 3, 4, 5).
  - `test_negative_gain_lowers_income`.
  - API test `test_income_gains_shape`: `GET /finance/income?currency=USD` has `gains`, `fees` and `reconciliation`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.** Time a daily bucket over 3653 days on a generated ledger of 3,000 trades (`pytest -k slow --durations=5`, marked `@pytest.mark.slow` and not run in CI). If it takes over 5 s, narrow `holdings_on_days` to holdings with postings or prices in the range (spec §5).
- [ ] **Step 4: Run and see them pass**; `make backend-static`.
- [ ] **Step 5: Commit** `feat: count investment and FX gains as income, with a reconciliation to net worth`.

### Task 7: Average-cost pools (pure)

**Files:**
- Create: `backend/src/lararium/modules/finance/cost_pools.py`
- Test: `backend/tests/finance/test_cost_pools.py` (no database)

**Interfaces:**
- Consumes: `Txn`, `Leg`, `HoldingKey` (Task 4); `leg_values` and the trade-fee share (Task 5; expose `fee_shares(txn, values) -> dict[int, Decimal]` from `gains.py` for this).
- Produces:

```python
@dataclass(frozen=True)
class Pool:
    quantity: Decimal          # known + unknown; negative for a short
    unknown_quantity: Decimal
    cost: Decimal              # of the known quantity, in the report currency

@dataclass(frozen=True)
class Sale:
    transaction_id: UUID
    booking_date: date
    key: HoldingKey
    quantity: Decimal          # positive
    proceeds: Decimal | None
    cost: Decimal | None       # of the known share
    realised: Decimal | None   # None when proceeds are missing
    fees: Decimal
    unknown_share: Decimal     # 0..1, the part sold from unknown-cost quantity

def replay(txns: Iterable[Txn], report_currency_id: UUID) -> tuple[dict[HoldingKey, Pool], list[Sale]]
```

- The events are the spec §4.5 table, row by row.
- Only non-fiat holdings on `holding` sides have pools.
- A transfer in kind is a Txn whose same non-fiat instrument departs one holding-side key and arrives at another: the departing average cost moves with the quantity, in proportion for unknown quantity.
- Corporate actions across instruments move cost by arriving market value, and their cash share is a `Sale`.
- A given-up coin without its own unit is a `Sale` at its `leg_values` value.
- Shorts are as the table says.
- A Txn with a None value it needs leaves the pool's cost unknown for that quantity, so it moves into `unknown_quantity`.

- [ ] **Step 1: Write the failing tests:**
  - `test_buy_sell_realised`: buy 10 at 100 plus a fee of 1, sell 4 at 120 with a fee of 1; realised = 480 − 1 − 4 × 100.1.
  - `test_split_keeps_cost` (property).
  - `test_transfer_carries_cost` (property).
  - `test_reward_cost_is_income_value`.
  - `test_opening_balance_unknown_cost`, `test_unknown_taken_in_proportion`.
  - `test_short_then_cover`.
  - `test_given_up_coin_is_sale`.
  - `test_merger_moves_cost`.
  - `test_void_not_replayed` (Review Focus 2: the loader drops it; this pins that `replay` is given none).
  - `test_pool_never_negative_cost_on_long` (property).
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement `replay`.**
- [ ] **Step 4: Run and see them pass**; `make backend-static`.
- [ ] **Step 5: Commit** `feat: replay average-cost pools and sales`.

### Task 8: The investments report and endpoint

**Files:**
- Create: `backend/src/lararium/modules/finance/investments.py`
- Modify: `schemas.py`, `api.py`
- Test: `backend/tests/finance/test_investments.py`

**Interfaces:**
- Consumes: `load_events` (from the ledger's first booking day to `end`), `replay`, `holding_gains(..., bucket=None)`, `holdings_asof(end)`.
- Produces:
  - `async def investments_report(session, start, end, excluded, *, currency: ReportCurrency, group_by: Literal["account", "kind"]) -> InvestmentsReport`.
  - Fields as spec §4.8:
    - `holdings`: non-zero quantity at `end`, or a non-zero range gain. Money holdings carry only `range_gain` and `category` "fx". Snapshots-mode accounts are not listed.
    - `sales` in `start..end`, newest first.
    - `groups: list[InvestmentGroup(name, cost, value, gain_since_bought, range_gain, range_fees)]` and `total` likewise.
    - `missing_count`.
  - `gain_since_bought_pct` is `gain / cost × 100`, null when the cost is unknown or 0.
  - `GET /finance/investments?start&end&currency&group_by=account` → `InvestmentsOut`; the range defaults as `_year_to`.

- [ ] **Step 1: Write the failing tests:**
  - `test_range_gain_matches_income`: the sum of holdings' `range_gain` (investment and fx) equals the income report's gains for the range.
  - `test_cost_and_since_bought`.
  - `test_sales_in_range_only`.
  - `test_group_by_kind`.
  - `test_snapshots_account_not_listed`.
  - API `test_investments_endpoint`, with `currency=USD`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and see them pass**; `make backend-static`.
- [ ] **Step 5: Commit** `feat: an investments report with cost, value and realised sales`.

### Task 9: eToro Money transfers to MoneyFarm post on the MoneyFarm account

**Files:**
- Modify: `backend/src/lararium/modules/finance/etoro/accounts.py`, `etoro/records.py` (`_counterparty`, `cash`, module doc), `etoro/normalize.py` (`NORMALIZER_VERSION = "etoro-norm-7"`)
- Modify: `docs/superpowers/specs/2026-11-22-etoro-trading212-design.md` §5.12 "eToro Money ↔ MoneyFarm": one sentence pointing at the new spec's §4.2a
- Test: `backend/tests/finance/etoro/` (the file that tests `internalTransfer`)

**Interfaces:**
- Produces: `def moneyfarm_account(run: Run) -> UUID | None`, the finance account of the balances' `MoneyFarm` entry (`run.account_types`/`run.accounts`), or None.
- Behaviour:
  - An `internalTransfer` naming MoneyFarm (`_MONEYFARM`) and not Trading posts its other side on that account, not through `transfer_contra`. A transfer from MoneyFarm posts in reverse.
  - With no MoneyFarm in the balances, it stays on Unassigned and is flagged `UNKNOWN_INTERNAL`.

- [ ] **Step 1: Write the failing tests:**
  - `test_moneyfarm_transfer_posts_on_moneyfarm`: eToro Money −500 GBP to MoneyFarm gives two postings on own accounts. `cash_flow` has no spending, and net worth is unchanged (MoneyFarm's snapshot rules it).
  - `test_moneyfarm_transfer_without_account_flagged`.
  - `test_normalizer_version_replays`: a connection on `etoro-norm-6` re-posts on the next sync.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.** Check that `ledger.post_transaction` accepts a posting on a `snapshots` account; if it refuses, stop and report (spec §4.2a).
- [ ] **Step 4: Run** `tests/finance/etoro` and see it pass; `make backend-static`.
- [ ] **Step 5: Commit** `fix: post eToro Money transfers to MoneyFarm on the MoneyFarm account`.

### Task 10: Web currency picker; Overview, Income and Spending in the chosen currency

**Files:**
- Create: `web/src/lib/currency.ts`, `web/src/components/CurrencyPicker.tsx`
- Modify: `web/src/router.tsx`, `web/src/components/CategoryReport.tsx`, `web/src/pages/OverviewPage.tsx`, `IncomePage.tsx`, `SpendingPage.tsx`, `web/openapi.json`, `web/src/api/*` (generated)
- Test: `web/src/lib/currency.test.ts`, `web/src/pages/OverviewPage.test.tsx`, `IncomePage.test.tsx`, `SpendingPage.test.tsx`

**Interfaces:**
- Consumes: the `currency` query param and the new response fields (Tasks 1, 2, 6), after `make openapi`.
- Produces:
  - `type CurrencySearch = { currency?: string }`; `readCurrencySearch(search): CurrencySearch`. `readRangeSearch` callers in `router.tsx` merge it: the routes `/`, `/income`, `/spending` and later `/investments`.
  - `useReportCurrency(initial?: string): [code: string | undefined, set: (code: string) => void]`. The order is: the search param, else `localStorage["lararium.reportCurrency"]`, else the setting. `set` writes local storage and the search param (`navigate({ search: … , replace: true })`), never the setting.
  - `<CurrencyPicker value onChange />`: a `LabelledSelect` of visible fiat instruments (`listInstruments`, kind `fiat`), labelled "Currency".
  - Every report query key gains the currency; every fetch passes `currency`.
  - Links between the Overview's cards and the Income and Spending pages carry `currency` with the range.
- Overview (§4.4, §4.6):
  - The income card includes the `investment` and `fx` categories, with labels "Investment returns" and "FX gains" (`lib/category.ts`).
  - A negative category bar is drawn below the others in the spending colour.
  - One line under income and spending shows the non-zero reconciliation parts, as the missing-prices line does: "Moved in kind", "Coins spent on fees", "Unexplained", "Not counted as spending".
- Income page: below the entries table, a "Gains" table (account, instrument, category, amount, of which fees) from `gains`, under the same account and category filters. A "Fees" figure goes beside the total when non-zero.

- [ ] **Step 1: Write the failing tests:**
  - `currency.test.ts`: the search param wins over storage and storage over the setting; `set` writes both.
  - `OverviewPage.test.tsx`: `test picks USD and refetches` (requests carry `currency=USD`); `test shows negative investment bar`; `test reconciliation line hidden when all zero`.
  - `IncomePage.test.tsx`: `test lists gains rows`; `test gains not selectable`.
  - `SpendingPage.test.tsx`: `test passes currency`.
- [ ] **Step 2: Run them and see them fail** (`cd web && pnpm test --run src/lib/currency.test.ts src/pages`).
- [ ] **Step 3: Run `make openapi`**, then implement.
- [ ] **Step 4: Run** the tests, `pnpm typecheck` and `make openapi-check`.
- [ ] **Step 5: Commit** the source files, `web/openapi.json` and `web/src/api`: `feat: pick the currency the Overview, Income and Spending pages report in`.

### Task 11: The Investments page, and the README

**Files:**
- Create: `web/src/pages/InvestmentsPage.tsx`, `web/src/pages/InvestmentsPage.test.tsx`
- Modify: `web/src/router.tsx`, `README.md`, `README.zh-CN.md`, `web/openapi.json`, `web/src/api/*`

**Interfaces:**
- Consumes: `GET /finance/investments` (Task 8), `useReportCurrency`, `CurrencyPicker` (Task 10), `RangePicker`.
- Produces:
  - Route `/investments` (`validateSearch` with range and currency), added as the fourth tab of the Overview section, after Spending (the spec's "third tab" predates the Spending page).
  - The page follows spec §4.5's sketch:
    - range picker, currency picker, and group-by `Segmented` ("Account" / "Kind");
    - the holdings table, grouped with group totals;
    - "unknown" where `cost` is null or `unknown_quantity` > 0 (with a mark);
    - the "Sold in this range" table;
    - the missing-prices notice as the Overview words it.
  - README, both languages: a section "Investment returns and currencies". It covers:
    - what counts as investment and FX gains;
    - that trade fees come off returns, not spending;
    - average cost;
    - the reconciliation line;
    - the currency picker;
    - that snapshots-only accounts (MoneyFarm) show their change as unexplained.

- [ ] **Step 1: Write the failing tests:**
  - `test renders holdings grouped by account`.
  - `test unknown cost shown as unknown`.
  - `test group by kind`.
  - `test passes currency and range`.
  - `test sales table`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement**; `make openapi` if Task 8's schema changed since.
- [ ] **Step 4: Run** the tests, `pnpm typecheck` and `make openapi-check`.
- [ ] **Step 5: Commit** `feat: an Investments page with cost, value, gains and sales`. A separate commit `docs: explain investment returns and the currency picker in the README` holds both READMEs.

### Task 12: Mark the spec built and check the whole branch

**Files:**
- Modify: `docs/superpowers/specs/2026-11-28-investment-returns-design.md` (`Status: approved` → `built`; add one line under §6 for each call the build made that the plan names as "my call")

- [ ] **Step 1: Run the full backend suite once** on the remote host: `DOCKER_HOST=ssh://docker-test make check`. Expected: green, apart from the known order-dependent core failures if `tests/finance/monzo` runs first.
- [ ] **Step 2: Run the web suite**: `cd web && pnpm test --run && pnpm typecheck`.
- [ ] **Step 3: Commit** `docs: mark the investment-returns design built`.
- [ ] **Step 4: Post-deploy checks for the owner** (written in the PR body, not run here): the Overview's reconciliation line on real data; IBKR and Binance trades show their fees under "of which fees", not as spending; switching to USD changes every figure; an account in snapshots mode is not listed on the Investments page.
