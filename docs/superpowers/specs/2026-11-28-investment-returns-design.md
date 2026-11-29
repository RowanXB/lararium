# Design: investment returns, FX gains and a currency switch

- Date: 2026-11-28
- Status: built (2026-11-28)
- Builds on: `main` at `ebe562f`; the cash-flow report (`backend/src/lararium/modules/finance/cashflow.py`), the Income page (`income.py`, income-categories design `2026-11-27-income-categories-design.md`), valuation (`valuation.py`, migration `0006`)

## 1. Intent

The owner wants to see what their investments earn. Today the Income page counts interest, dividends, share lending and coin rewards, but not what a holding gains or loses as its price moves, bought or sold. To the owner these are the same thing: money their money made. The income-categories design listed "gains from a held asset's price moving" as a non-goal; the owner reversed that on 2026-11-28.

Three things are wanted:

1. **Investment returns in income.** Over any range, what the owner's holdings gained or lost counts as income, beside interest and dividends.
2. **FX gains in income, as a category of their own.** Cash held in a currency other than the one being reported in rises and falls with the rate; that is counted too, apart from investment returns.
3. **An investment view** showing, per holding, what it cost, what it is worth, what it has gained since it was bought, and what it gained over the range; and, per sale in the range, what was realised.

And across the reports: **a currency switch.** The owner picks the currency the Overview, the Income page and the investment view report in (for example USD), and every figure is computed in it.

Today net worth's change over a range is not income less spending; the difference is mostly price and FX moves. After this work the two agree, except for the parts named in §4.6.

## 2. Goals, non-goals, anti-goals

**Goals**

1. Income gains two categories, `investment` and `fx`, holding each holding's mark-to-market gain over the range (§4.2). A loss is a negative amount and lowers the total.
2. Trade fees (a fee posted in the same transaction as a trade) are taken out of spending and out of the traded holding's gain, so the investment return is net of fees. The return's fees are also shown as their own figure (§4.3).
3. For any range and currency: income less spending equals net worth's change, less the parts §4.6 names. Each part is reported.
4. The Income page and the Overview still agree (income-categories goal 7): the page's total plus money moved in from hidden accounts equals the Overview's income.
5. An investment view lists every holding with quantity, cost, value, gain since bought (amount and percentage), the range's return and fees, and every sale in the range with its proceeds, cost and realised gain (§4.5).
6. Every report takes a currency. The default is the setting `finance.reporting_currency`; the web keeps the owner's pick (§4.7).
7. Nothing is stored that a ledger write would have to keep up to date: every figure is computed when asked for.

**Non-goals**

- A tax report: no same-day or 30-day matching rules, no capital-gains summaries, no ISA/GIA split.
- Other cost methods (FIFO, specific lots), or a method switch.
- Showing broker-reported P&L (IBKR `fifoPnlRealized`, Trading 212 `unrealizedProfitLoss`, eToro `pnl`). They may be used in tests only.
- Splitting a security's gain into its price part and its FX part. A US share's gain in a GBP report includes the dollar's move; `fx` is for money holdings only.
- A list of stablecoins. A stablecoin is a coin like any other: its moves are `investment`.
- An owner's category on a gain. A gain is no transaction, so it has no source reference to key one by.
- Changing what the global setting does, or the versioned `v1_*` SQL functions that BI and MCP call.
- Moving a coin spent on a non-trade fee (a withdrawal or network fee) into spending. It stays outside income and spending as today, and is reported in §4.6.

**Anti-goals**

- A stored lot, pool or gain table, or anything a rollback, re-import, replay or transfer re-pairing would need to rewrite.
- Counting a coin reward twice: once as `reward` income and again as gain from nothing.
- A gain from a quantity the ledger cannot explain (a snapshot's drift, or the change of a `snapshots` account) shown as investment return.
- Money moved between two own accounts counted as spending.
- A second definition of what a flow is: `cashflow.flows` stays the one definition, and the gains are built from the same valuation rules.

## 3. Approaches

**A. Compute on request (chosen by the owner).** The period gains come from holdings' values at period boundaries and the valued postings inside each period, in SQL. The cost pools for the investment view are replayed in Python from the postings, oldest first, on each request. No new tables. A rollback, re-import or replay is reflected the next time a page loads. A personal ledger has a few thousand trades, which a replay handles quickly.

**B. A stored cost-pool table kept up to date on every ledger write.** Faster pages, but every writer (imports and their rollback, connector replays, transfer pairing and its heal) would have to update it, and a missed path leaves wrong figures with no sign. Rejected.

**C. Broker-reported figures.** Least work, but Binance and Bitcoin wallets report none, and the brokers' methods differ (IBKR FIFO, others not), so totals would mix methods. Rejected for the figures; IBKR's FIFO numbers may cross-check tests.

For the period return, mark-to-market (realised and unrealised together) was chosen over realised-only. It needs no cost method, it agrees with net worth, and it shows a fall in the period it happens.

## 4. Design

### 4.1 Terms

- A **holding** is one (account, instrument) pair in an account in reports. System accounts other than the owner's own are not holdings; In transit is handled as `valuation.py` handles it.
- A **money holding** is one whose instrument is `fiat`. Every other kind (`equity`, `etf`, `fund`, `bond`, `crypto`, `option`, `cfd`, `other`) is a **security holding** here, stablecoins included.
- The **report currency** is the currency the request asks for, else the setting.
- **Value of a holding on a day** is what net worth gives it: quantity per the account's balance mode, times the latest price on or before the day, times the FX rate of the price's currency into the report currency on the day (`v1_valuation_asof`'s rules, with the currency as a parameter, §4.7).

### 4.2 A holding's gain over a period

For a holding and a period from `s` to `e`:

```
gain = value(e) − value(s − 1) − contributions
```

`contributions` is every quantity change of the holding inside the period, each valued in the report currency on its booking day:

| Quantity change | Valued at |
|---|---|
| a posting with `cost_per_unit` or `price_per_unit` (a trade leg) | quantity × that unit × FX of its instrument on the day |
| a posting on a money holding | quantity × FX on the day |
| a trade fee posting (§4.3) | as any posting on the holding it is paid from (so that holding's gain is unchanged); its value is then charged to the traded holding's gain |
| a posting on a security holding without a unit, in a transaction the source states is a corporate action | zero: value is not added or taken, only the quantity changes |
| any other posting on a security holding without a unit (a transfer leg in kind, a reward, an opening balance, an arrival or departure in kind, a coin spent on a non-trade fee) | quantity × its value per unit on the day (§4.1) |
| a change of quantity no posting explains in a `hybrid` account (a snapshot that differs from the postings) | its value on the snapshot's day; also reported as unexplained (§4.6) |

**A `snapshots` account** (MoneyFarm ISA today) has no trades, only reported balances, and valuation ignores its postings. It has no gain (owner, 2026-11-28). The change of its value that the postings on it do not explain (money moved in or out, §4.2a, valued by the table above) is reported as unexplained (§4.6), as a `hybrid` account's drift is. The investment view does not list it.

**A transaction's legs cancel.** Any transaction that swaps one holding for another (a trade, a currency conversion, a transfer settlement in two currencies, a corporate action into another instrument) has legs that add up to zero in the report currency. The rule, my call:

values are fixed in this order, and the legs left at the end take what makes the sum zero, shared by their market value on the day:

1. a leg in the report currency, at its quantity (rate 1);
2. a leg with a unit, by that unit (in the unit's instrument, which may itself be a coin valued at its market price);
3. if no leg is left without a value, stop (a residual within rounding is ignored);
4. a departing leg (negative quantity) without a value, at market;
5. the arriving legs left take the rest.

This rule overrides the table above for the legs of such a transaction; the table applies to every other posting. A trade's fee postings are not legs (§4.3).

So a conversion's spread (the dealer's rate against the reference rate) lands as `fx` on the holding in the other currency, never on a holding in the report currency; and on Binance the quote coin given up for the base coin is worth what the base coin cost.

So a buy at the market price adds no gain; a split adds none; a coin reward, already counted as `reward` income at its value on its day (income-categories §4.4), is a contribution at that same value, so only its later moves are gain; a transfer between own accounts is a departure from one holding and an arrival in the other at the same value, which cancel.

A holding's gain is `fx` if it is a money holding and `investment` otherwise. A money holding in the report currency has no `fx` gain: every posting is valued at 1.

Which sources state a corporate action: IBKR's Corporate Actions section (`ibkr.corporate_action`, typed in `ibkr_corporate_actions`). IBKR posts each row as its own transaction against Unassigned; the rows of one action share `actionID` and are read as one event (my call):

- a quantity change of the same instrument (a split, a reverse split) is valued at zero, as in the table above;
- across instruments (a merger, a spin-off, an ISIN change), the event's legs cancel as one transaction's would: what arrives (cash at FX, securities at market) is the value of what departs;
- cash in the event is no flow (not income): it is the departing security's proceeds, as a sale's would be.

The builder checks the other connectors' documentation for a corporate-action record they post and adds it only where one exists. How the report learns it (a join on the typed tables, or a typed marker on the transaction) is the builder's call.

**Periods.** A range's buckets (day, week, month, as the cash-flow report has) each get the gain of their own days, so the periods add up to the range.

**Missing values.** A holding whose value at either end of a period, or whose any contribution valued at market, lacks a price or FX rate gets no gain for that period and is counted in `missing_count`, as a flow without a rate is today.

**Excluded accounts.** A holding in an account left out of reports has no gain. A security moved in kind between it and an account in reports is an arrival or departure at market value on the side in reports, as money moved to a hidden account is a flow today.

### 4.2a Money moved into MoneyFarm

Today an eToro Money internal transfer that names MoneyFarm posts its other side against Unassigned (eToro design §5.12), so it is **spending** in the cash-flow report while MoneyFarm's balance rises in the same sync. Income less spending then falls by money that never left the owner, and §4.6 would show the same amount again as MoneyFarm's unexplained change.

The eToro connector instead posts that other side on the MoneyFarm ISA account (the connection's account map names it). The transaction then moves money between two own accounts, so it is no flow, and it is not part of MoneyFarm's unexplained change. Valuation ignores a snapshots account's postings, so net worth does not change. A transfer back from MoneyFarm posts the same way, in reverse. The existing records are re-posted by the connector's replay (the builder bumps whatever version the eToro connector replays on). The builder checks that nothing refuses a posting on a `snapshots` account.

Money reaching a `snapshots` account any other way (a bank transfer straight to MoneyFarm) is not handled: a `snapshots` account carries no identifier to recognise one. Such a transfer would show as spending and as MoneyFarm's unexplained change.

No real MoneyFarm data was available to check this; the tests use synthetic records. Whether eToro's API would give a funded MoneyFarm's positions is not known: eToro's API reference lists no MoneyFarm or ISA endpoint (checked 2026-11-22 and 2026-11-28), only its entry in the balances list.

### 4.3 Trade fees

A **trade fee** is a posting with `is_fee` in a transaction that also has a posting with `cost_per_unit` or `price_per_unit` on a security holding. Today IBKR's commission, Trading 212's fees on an order and Binance spot's commission (often in BNB) are trade fees. A fee in a transaction without such a posting (a Binance withdrawal fee, a Bitcoin network fee, a Monzo fee, an FX conversion's fee) is not, and stays as it is today.

- In the cash-flow report, the flow mirroring a trade fee (its counterpart on Unassigned) is no spending. This changes `cashflow.flows`, the one definition, so the Overview and every report agree.
- The fee's value on its day is taken from the gain of the transaction's security holding (with several security legs, shared by the absolute value of each leg; my call). The holding it is paid from counts the posting as an outflow like any other, so a commission paid in USD cash is not read as an `fx` loss on that cash, and a commission paid in BNB is not read as a loss on the BNB held.
- The investment view and the Income page show the fees inside the investment return as a figure of their own ("of which fees").

A new connector must post its trade fees in the trade's transaction for this to apply; a test pins that each connector's trade fixture has its commission there.

### 4.4 Income

`income_report` and `cash_flow` add, for the range and bucket:

- per period and per category, the holdings' gains (`investment`, `fx`), next to the flows' categories;
- the totals include them;
- the Income page's entries gain one row per holding and category with a non-zero gain in the range: account, instrument, amount, category, and for `investment` the fees. These rows carry no transaction id and take no owner's category; the bulk category picker skips them. The account filter applies to them; the category filter shows them under `investment` or `fx`.

The two category keys are reserved: an owner's category may not be `investment` or `fx` (as `uncategorised` is reserved today).

The Overview's income figure, its "Where it came from" card and the income-less-spending figures include the gains. A category bar may be negative; the card shows it below the others in the spending colour. `% of income` is computed on the total as it is.

### 4.5 The investment view

A page at `/investments`, a fourth tab after Spending, using the same range picker and currency picker.

```
Overview | Income | Spending | Investments

[30d] [90d] [1y] [Custom]     Currency: [GBP v]     Group by: [Account v]

                     Quantity  Cost      Value     Since bought        This range   Fees
IBKR
  VWRL                    120  9,400.00  11,050.00  +1,650.00  17.6%    +310.00     −4.00
  USD cash             250.00                                            −6.20 (fx)
Cold wallet
  BTC                    0.40  8,000.00  14,200.00  +6,200.00  77.5%    −900.00
  ETH                    1.20  unknown    2,900.00   unknown            +120.00

Sold in this range
  Date        Holding        Quantity  Proceeds  Cost      Realised   Fees
  2026-03-04  VWRL · IBKR          10    980.00    790.00   +190.00   −1.00
```

(Amounts invented.) Group by account or by instrument kind. Money holdings are listed with their `fx` gain only.

**Cost: average cost per holding.** Each security holding has a pool of quantity and cost in the report currency, replayed from its postings in booking order (then by occurred time, then transaction id):

| Event | Pool |
|---|---|
| buy (a trade leg with `cost_per_unit`) | quantity + q; cost + q × unit × FX on the day + the trade fee share (§4.3) |
| sell (a trade leg with `price_per_unit`) | realised = q × unit × FX − fee share − q × average cost; quantity − q; cost − q × average cost |
| transfer in kind between own accounts (a paired transfer whose legs are this instrument) | the departing pool's average cost moves with the quantity to the arriving pool |
| a coin given up in a trade without a unit of its own (Binance's quote coin, a convert's given side, BNB paid as a trade fee) | a sale at the value §4.2 gives the leg: realised as for a sell, listed under sales |
| reward (an income-kind transaction) | quantity + q; cost + its income value |
| corporate action, same instrument (§4.2) | quantity changes, cost does not |
| corporate action across instruments | the departing pools' cost moves to the arriving securities in proportion to their value; the share that leaves as cash is realised as a sale |
| a sale taking the quantity below zero (a short) | the pool goes negative at the sale's proceeds per unit; a buy that brings it back towards zero realises against that average; a buy past zero opens a long pool for the rest |
| opening balance, arrival in kind not from an own account, quantity a snapshot adds | quantity + q of **unknown cost** |
| departure in kind not to an own account, coin spent on a non-trade fee, quantity a snapshot removes | quantity − q, cost − q × average cost; no realised figure |

A pool keeps its known and unknown quantities apart; a departure takes from both in proportion. A holding with unknown quantity shows its cost and gain since bought as "unknown" for that part: known figures for the known part, and a mark that some is unknown. A sale taking from unknown quantity shows its realised figure as unknown for that share. The totals (per group and overall) add every holding's value, and the cost, value and gain since bought of the known part only, so the known part's value less its cost is its gain since bought; they say how many holdings hold some quantity of unknown cost, and are marked when any do.

The view's **since bought** is value − cost; **this range** is §4.2's gain over the range as one period, the same number the Income page counts when no value is missing (with one missing, each leaves out the periods it bounds, so the two can differ); **realised** is per sale. A pool's cost is in the report currency at each event's day, so switching currency recomputes it.

Average cost is the owner-approved method (2026-11-28): close to how UK rules pool shares and coins, it handles splits by construction, and needs no lot matching.

### 4.6 What still differs from net worth's change

For a range and currency, the reports return a reconciliation:

```
net worth change = income − spending
                 + moved in kind (arrivals − departures not from/to own accounts, not rewards, at market)
                 + coins spent on non-trade fees (negative, at market)
                 + unexplained (snapshot drift in hybrid accounts, and the change of
                   snapshots accounts less money moved in or out, at market)
                 − not spending (outflows the source marks not spending, include_in_spending false)
                 + left out (values missing a price or FX rate)
```

`moved in kind`, `non-trade coin fees`, `unexplained` and `not spending` are returned by the cash-flow and income reports as their own figures. The Overview shows them only when non-zero, in one line under income and spending, as it shows missing prices today. Opening balances are where history starts: an opening balance inside the range counts as moved in kind.

Property test: this identity holds for any generated ledger, within rounding.

### 4.7 The currency switch

**Backend.** Every report endpoint takes an optional `currency` (an ISO 4217 code of a fiat instrument in the ledger): `/finance/net-worth`, `/finance/holdings`, `/finance/cash-flow`, `/finance/income` and the new `/finance/investments`. Without it, the setting applies, as today. An unknown code is a 422 (`NotACurrencyError`).

The valuation SQL reads the reporting currency from `core.settings` inside `v1_valuation_asof` and the flows query's `reporting` CTE. A migration adds `v2_valuation_asof(p_day date, p_currency uuid)` (and whatever v2 helpers it needs) with the currency as a parameter; `v1_*` stay as they are, so BI and MCP are unchanged. The Python reports call v2 with the requested currency; the flows query takes it as a bind parameter.

FX data: ECB rates are stored from EUR to every fiat in the ledger and `v1_fx_rate` crosses through EUR, so any ledger currency can be reported in without new data. A rate missing on a day is a missing value as today.

**Web.** One currency picker shared by Overview, Income and Investments, listing the ledger's fiat currencies, defaulting to the setting. The pick is kept in the browser (local storage) and is also in the page's search params, so a link opens in the same currency. It never writes the setting.

### 4.8 API

`GET /finance/investments?start&end&currency&group_by` returns:

- `start`, `end`, `currency`;
- `holdings`: per holding `account_id`, `account_name`, `instrument_id`, `symbol`, `kind`, `quantity`, `cost` (null when wholly unknown), `unknown_quantity`, `value` (null without a price or rate), `gain_since_bought`, `gain_since_bought_pct`, `range_gain`, `range_fees`, `category` (`investment` or `fx`), `status` (`ok`, `missing_price`, `missing_fx`);
- `sales`: per sale in the range `transaction_id`, `booking_date`, `account_id`, `symbol`, `quantity`, `proceeds`, `cost`, `realised`, `fees`, `unknown_share`;
- totals per group and overall: `value` (all of it), `cost`, `known_value` and `gain_since_bought` (of the known part), `unknown_cost_count` (holdings with some quantity of unknown cost), `range_gain`, `range_fees`; and `missing_count`.

`/finance/cash-flow` and `/finance/income` gain the categories, the period amounts and the reconciliation figures of §4.4 and §4.6; their existing fields keep their meaning except that totals now include gains and trade fees leave spending.

## 5. Constraints

- Migration number: after the highest on `main` when this lands (`0050` today). Draft PR #49 holds `0051`–`0058`; whichever lands second renumbers.
- `cashflow.flows` stays the one definition of a flow; the gains reuse its valuation rules, not a copy.
- Decimal strings, never floats, with the cash-flow report's fixed scale (`report_scale.REPORT_PLACES`).
- Ranges are bounded as today (`require_series_range`). A daily bucket over the longest range values every holding at every day's boundary; the builder checks that this stays within the page's current response times and narrows the work (values only at boundaries and at priceless contributions) if not.
- Repo documents and tests use invented amounts and names.
- Tests: property tests (Hypothesis) pin the invariants: §4.6's identity; periods add up to the range; a buy or sell at the day's market price adds no gain other than its fees; a split changes neither gain nor cost; an own transfer in kind adds no gain and carries cost; a reward is counted once; a money holding in the report currency has no `fx` gain; with every FX rate 1, any currency gives the same numbers; the Income page and the Overview still agree. Container tests run on the remote Docker host; CI runs the rest.

## 6. Left to the builder

- Names of functions, SQL functions, schema classes and components; the exact shape of the v2 SQL and the shared queries.
- How the corporate-action fact reaches the report (§4.2).
- Paging the investment view's sales list (return all unless a year proves too many).
- Calls made here without the owner's word, open to correction: holdings per (account, instrument) rather than per instrument across accounts; snapshot drift in a `hybrid` account valued at market and reported as unexplained; eToro Money's transfers naming MoneyFarm posted on the MoneyFarm account instead of Unassigned; trade fee defined as an `is_fee` posting in a trade's transaction, shared by leg value when several; FX conversion fees not trade fees; negative categories shown in the spending colour; the investment view as a fourth tab, after Spending; the currency pick in local storage and search params; unknown cost for opening balances and arrivals in kind, taken in proportion on departure; a departure in kind or non-trade coin fee taking average cost with no realised figure; reserved category keys `investment` and `fx`; a swap's legs valued so they cancel, in the order of §4.2 (so a conversion's spread is `fx` on the other currency); IBKR corporate-action rows of one `actionID` read as one event, their cash no flow; a coin given up in a trade without its own unit realised as a sale; short positions as a negative pool; outflows marked not spending as their own reconciliation part.
  Calls the build made:
  - Income page: gains are a separate "Gains" list beside the entries, not entry rows, since entries carry transaction ids for the category picker and a gain has none.
  - Investments is the fourth tab, after Spending (the Spending page postdates this spec); the Spending page also takes the currency switch.
  - Snapshot drift in a hybrid account is an event on the snapshot's own day, valued at that day's price and counted as unexplained; the cost pools take it in date order (an addition at unknown cost, a removal at average cost). A snapshot that counted a posting booked later has a leg on that posting's day taking the count back (of several snapshots that each counted it, the first, whose drift took it in; a snapshot on the booking day has its own drift net of that leg); the pools replay each leg on its own day: a buy counted early arrives of unknown cost, so a sale in between can take it, and leaves after the buy, its unknown part first; a sale counted early leaves the pool as it is (taking it out early would change the average cost the trades in between take), and only a pool as it stands before the sale is booked leaves it out, at average cost. The plan first valued drift at each period's end, which broke "periods add up" and "the Investments range figure is the Income page's", so the build follows section 4.2 as written.
  - Trading 212 states corporate actions too (its non-trade, non-transfer fill types), read as corporate actions like IBKR's. eToro, Binance and Bitcoin state none (checked in the connector code and repo specs).
  - A corporate action's taxes stay spending; only the event's cash is no flow. A fee's mirror on Unassigned is recognised by posting order (fees before their mirror), which every connector writes today, and only on an account flows are on (income, expense or equity): a posting to one of the owner's own accounts is never a mirror.
  - In a corporate action across instruments, what arrives is fixed (cash at FX, securities at market) and what departs takes the rest.
  - A swap needs something arriving and something departing; several instruments moving one way are moves in kind.
  - A merged IBKR action keeps each leg's own booking day, and all its rows are read even when some fall outside the range.
  - One Trading 212 acquisition's fills are not linked, so its new shares arrive at unknown cost and the old shares' cost leaves with them; grouping the fills is open for the owner.
  - A daily breakdown of cash flow or income covers at most 366 days (a 422 beyond); week and month cover the whole range.
  - `missing_count` counts each holding left out once over the range, as a flow without a rate is counted once.
