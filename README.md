# Lararium

English | [简体中文](README.zh-CN.md)

A lararium was the shrine in a Roman home where the Lares, the household's guardian
spirits, lived. This project is your household's lararium: your finances and, over time,
the rest of your life's data, self-hosted and kept by you. Its AI assistants will be its
lares.

A self-hosted, read-only personal finance system: a double-entry ledger, balance
snapshots, prices and FX rates, and a net worth view. Python 3.13 (FastAPI) on
PostgreSQL 18 with a React SPA, deployed with Docker Compose and reached only through
Tailscale. Licensed under AGPL-3.0-or-later.

## Local development

Requirements: Docker (with buildx, daemon running), uv, Python 3.13, Node 24, pnpm 11, git.

Run every check (lint, format, types, import contracts, backend tests against a throwaway
PostgreSQL container, the dependency licence check, the OpenAPI/client drift check, web
typecheck and tests). It installs strictly from `backend/uv.lock` and `web/pnpm-lock.yaml`
and fails if either is stale:

```bash
make check
```

The test containers can run on another Docker host you reach over ssh (your user there must be
able to use Docker, the daemon's socket must be at /var/run/docker.sock, and sshd there must
allow TCP and Unix-socket (stream-local) forwarding, which is the OpenSSH default). The daemon's
socket and the database port are forwarded over ssh, and the port is published on that host's
loopback only:

```bash
DOCKER_HOST=ssh://<host> make check
```

If a run ends without cleaning up (SIGKILL, SIGTERM, a closed terminal, out of memory, a dropped
connection), its containers stay on that host and its two ssh forwards may keep running here.
List the containers, then remove them with `docker rm -f`. When no other test run is in progress, stop the forwards with `pkill`:

```bash
docker -H ssh://<host> ps -a --filter label=org.testcontainers=true
```

```bash
pkill -f 'ssh -N -o ControlMaster=no -o ControlPath=none'
```

To run the app, start a development database (roles are created by the same init script
the deployment uses), migrate it, then start the API with auto-reload:

```bash
docker run -d --name lararium-dev-db -p 127.0.0.1:5432:5432 \
  -e POSTGRES_PASSWORD=dev \
  -e LARARIUM_OWNER_PASSWORD=owner -e LARARIUM_BACKEND_PASSWORD=backend \
  -e LARARIUM_WEBHOOK_IN_PASSWORD=webhook_in \
  -v "$PWD/infra/postgres:/lararium:ro" \
  -v "$PWD/infra/postgres/init:/docker-entrypoint-initdb.d:ro" \
  postgres:18

cd backend
LARARIUM_MIGRATION_DATABASE_URL=postgresql+psycopg://lararium_owner:owner@127.0.0.1:5432/lararium \
  uv run alembic upgrade head
LARARIUM_DATABASE_URL=postgresql+psycopg://lararium_backend:backend@127.0.0.1:5432/lararium \
LARARIUM_AUTH_MODE=dev \
  uv run uvicorn lararium.api.app:create_app --factory --reload
```

`LARARIUM_AUTH_MODE=dev` skips the Tailscale header check; never use it in a deployment. In a
second terminal, start the web dev server (it proxies `/api` to `127.0.0.1:8000`):

```bash
cd web
pnpm install --frozen-lockfile
pnpm dev
```

After changing the API, regenerate `web/openapi.json` and the typed client with
`make openapi` and commit both.

## Server deployment

On a server with Tailscale and Docker Engine 28 or later (or an older engine on a trusted
LAN; see the security model below):

```bash
cp infra/env.example infra/.env
chmod 600 infra/.env
# Fill in infra/.env: generate each password with `openssl rand -hex 32`, the master key
# with `openssl rand -base64 32`, and set LARARIUM_OWNER_LOGIN to your Tailscale login
# (e.g. you@example.com).
make up
tailscale serve --bg 8080
```

`make up` builds the images and starts PostgreSQL (`db`), runs the migrations once as
`lararium_owner` (`migrate`), then starts the API as `lararium_backend` (`api`), the
background worker (`worker`: connection syncs and periodic jobs) and Caddy
serving the SPA and forwarding `/api/*` (`web`). `make down` stops the stack; the data stays in the
`lararium_pgdata` volume, and statement files (uploaded, or fetched from IBKR) in
`lararium_documents`.

Open `https://<host>.<your-tailnet>.ts.net` from any device in your tailnet.

**Upgrading a deployment from before connectors.** Compose now requires
`LARARIUM_MASTER_KEY` and `LARARIUM_WEBHOOK_IN_PASSWORD`, so set both in `infra/.env` before the
next `make up` (the key with `openssl rand -base64 32`, the password with `openssl rand -hex 32`).
Then create the webhook receiver's role as **Existing databases** under
[Webhooks through Cloudflare Tunnel](#webhooks-through-cloudflare-tunnel) describes.

**If port 443 is already taken on the host**, serve on another HTTPS port instead:

```bash
tailscale serve --bg --https=8443 8080
```

and open `https://<host>.<your-tailnet>.ts.net:8443`. `tailscale serve` still supplies the
identity header, so nothing else changes. Don't put Lararium behind another reverse
proxy (e.g. an nginx already on 443) instead: traffic that bypasses `tailscale serve` can
forge `Tailscale-User-Login`.

### Security model

- The system is read-only: it never places orders, moves money or withdraws funds.
- All third-party credentials are read-only: when a connector needs an API key or token,
  create one that can only read.
- Private keys and seed phrases are never stored: wallets are tracked by public address
  only.
- Docker Engine 28 or later is recommended. On Linux, older engines (Synology ships 24) let
  another machine on the LAN that adds a route reach the containers directly, `web` and
  `api` included, and send the identity header itself. That is acceptable only on a trusted
  LAN: no devices you don't control, guest Wi-Fi isolated. Otherwise upgrade Docker, or
  firewall Lararium's Docker bridges from the LAN. Docker Desktop is not affected.
- The webhook receiver's database role (`lararium_webhook_in`) is write-only: it can insert rows
  into the webhook inbox, and cannot read them or touch any other table. It never gets the
  master key. Cloudflare terminates TLS, so it sees webhook payloads in plaintext; they are
  only used as a "sync now" signal, and the data itself is always fetched from Monzo by the
  worker.

### Access and header trust

The API authenticates requests by the `Tailscale-User-Login` header and admits only
`LARARIUM_OWNER_LOGIN`. That is only safe because of how the stack is exposed:

- `tailscale serve` is the only ingress. It accepts connections from your tailnet, sets
  `Tailscale-User-Login` to the caller's identity, and forwards to `127.0.0.1:8080`.
- The `web` service binds to `127.0.0.1:8080` only, and the `api` service publishes no
  ports at all: it is reachable only from Caddy on the compose network.
- Nothing else must be able to reach port 8080: no other reverse proxy, no port forward,
  no `tailscale funnel`, and no untrusted local users or containers on the host. Anyone
  who can reach it can send the header themselves and act as you.

Because `tailscale serve` attaches your identity to every request your browser sends,
including ones another site's page triggers, the API refuses any request whose
`Sec-Fetch-Site` or `Origin` shows it came from another site, reads included. Caddy also
forbids other pages from framing the app (`frame-ancestors 'none'`), so a lured click
can't act through a framed copy.

## Connecting Monzo

Monzo is a connector: the `worker` service syncs it every 30 minutes (and on "Sync now" or a
webhook) into the ledger. It only reads.

1. Set `LARARIUM_PUBLIC_BASE_URL` in `infra/.env` to the URL you open Lararium at (the
   `tailscale serve` URL, no trailing slash), and restart with `make up`. Without it the API
   refuses to create a connection.
2. At [developers.monzo.com](https://developers.monzo.com) create an OAuth client: confidential,
   with the redirect URI `<LARARIUM_PUBLIC_BASE_URL>/api/v1/connections/oauth/monzo/callback`
   (once a connection exists, the Connections page shows the exact value). Note its client ID
   and client secret.
3. In Lararium open Connections, add a Monzo connection with the client ID and secret, and
   choose Authorise. Monzo opens in your browser; sign in with the emailed link.
4. **Approve within 4 minutes.** Monzo asks you to approve the new access in the Monzo app.
   Only for the first 5 minutes after you approve does Monzo serve your full history, so
   Lararium polls for your approval for up to 4 minutes and then backfills everything at once.
   If you don't approve in time, or the backfill doesn't finish, the connection says so;
   authorise again to retry (you only get the last 90 days outside that window).
5. After that the connection syncs by itself. The worker runs up to 4 jobs at once, so one
   connection's approval wait doesn't hold up another's; one connection's jobs never overlap.

What syncs: your accounts (a joint account is a separate account), each pot as a child account
of its account, transactions (declined ones are skipped; pending ones are updated when they
settle or are reversed), and balance snapshots. Card payments are matched to merchants; pot
moves become transfers between the account and the pot. A deleted pot is closed, even one
deleted before you connected, so money that sat in it still counts towards net worth.

Two system accounts appear in the ledger:

- **Unassigned**: the other side of a synced transaction whose category you haven't assigned
  yet (every Monzo payment has two sides in a double-entry ledger).
- **Opening balances**: the other side of the opening adjustment that makes an account's
  balance start from what Monzo reports, so history that predates the sync window still adds up.

Credentials (the client secret and the OAuth tokens) are encrypted with `LARARIUM_MASTER_KEY`
before they are stored. **Back the master key up separately from your database dumps** (a
dump plus the key restores everything; a dump alone can't read the credentials). If the key is
lost, every stored credential is unreadable, and a connection can't be repaired in place: add
each one again, with its client secret, and authorise it. Then disable the old connection and
close its accounts and pots, so they stop counting towards net worth. The web app can't close
accounts yet, so use the API from a device on your tailnet: list them with
`GET /api/v1/finance/accounts`, and close each with `POST /api/v1/finance/accounts/<id>/close`
and the body `{"closed_on": "<today>"}`. Generate the key once with `openssl rand -base64 32`;
don't rotate it by editing `.env`.

### Verifying against your real Monzo account

The tests use synthetic responses written from Monzo's documentation. Before relying on the
connector, check them against your own account (nothing here changes anything in Monzo):

1. Create and authorise the connection, approving within 4 minutes.
2. Confirm the accounts, pots and the opening adjustment appear, and that Lararium's balance
   for the Monzo account equals the balance in the Monzo app.
3. Make a small card payment and see it arrive within about a minute (needs the webhook set up
   below; otherwise within 30 minutes or on "Sync now").
4. Save one response per endpoint (accounts, balance, pots, transactions with `expand[]=merchant`,
   webhook registration) to `private/monzo-samples/`, which git ignores. Strip names and
   account numbers if you share them.
5. Compare them with the fixtures in `backend/tests/finance/monzo/`:
   - the **counterparty** fields on transfers and payments from people;
   - **`metadata.pot_id`** on a transaction that moves money into or out of a pot;
   - the **401 body shape**: whether it carries `code` or `error` (the client reads both);
   - what a **reversed pending payment** looks like (the same transaction id with a
     `decline_reason`, a changed `amount` or `settled`, or no longer listed at all);
   - that Monzo answers **403 before you approve** in the app, as the client assumes.
6. Where reality differs, fix the fixtures and the normalizer using synthetic data, never the
   real responses.

Known gaps: a pending payment is fetched again until it settles or is voided, but one that
Monzo stops listing altogether stays pending; the reconciliation mismatch warning on the
connection is the signal. And history a sync needs that is older than the 89 days Monzo serves
outside the approval window (after a long outage, say) can't be fetched: the connection then
shows a "sync window limited" warning. To backfill it, disable the connection, then authorise
it again and approve within 4 minutes (a healthy connection can't be authorised directly).

## Transfers between your accounts

When money moves between two of your own accounts, Lararium changes both balances, and net
worth neither dips nor counts the money twice, even while it is on its way. It recognises a
transfer by the other side's sort code and account number (names vary too much to be used), so
it needs to know which bank accounts are yours. The examples use a Monzo connection and a
manual account called "Bank A". An imported row that prints only the other side's account number
(no sort code) identifies it too, when exactly one of your registered accounts has that number.
A row that prints only a sort code is weaker evidence: it pairs only with a row on the one
registered account with that sort code, when that row names no bank account and each is the
other's only candidate, and it never makes a transfer on its own.

### Manual accounts: hybrid, with an opening snapshot

Bank A has no connection, so it can't report its side of a transfer. Lararium posts an
*inferred* transaction on it instead, as soon as it sees Monzo's side, unless a row of the same
amount on Bank A may be that side (see *Needs attention* below). For that to move Bank A's
balance:

1. On the Accounts page, create the account with **Balance mode: Hybrid** (ledger type Asset,
   subtype Bank).
2. Save an opening snapshot: its balance in GBP as of a date, from a Bank A statement.

A hybrid account's balance is its latest snapshot plus whatever is posted after it. Transfers
dated before the snapshot are already in it, so they aren't counted twice. A transfer dated at or
before the account's first snapshot in that currency gets no inferred transaction at all: it is
settled against Opening balances, so the account's history before the snapshot doesn't change
either. Recording an earlier snapshot later moves the transfers after it back onto the account. Don't use
Transactions mode for a manual account unless you import its statements (Importing statements,
below): without them its balance would be only the transfers Lararium has seen. A Snapshots account ignores postings, so it can't carry identifiers; its Identifiers
section offers **Switch to hybrid** instead, which values it exactly as before (its latest
snapshot) plus anything posted after that.

### Registering identifiers

- **By hand**: on the Accounts page, open an account's **Identifiers** and add its sort code and
  account number (dashes and spaces are fine). Lararium then goes through the whole history:
  every past transaction naming that account becomes a transfer, and Bank A gets its inferred
  transactions. **Remove** undoes it.
- **From Suggestions**: the Transfers page lists each bank account your transactions name that
  isn't registered, with the names it appeared under, how many payments went out and came in,
  and the latest date. Pick which of your accounts it is and choose **Register** (the same as
  adding it by hand), or **Dismiss** one that isn't yours. Snapshots accounts aren't offered;
  the section names them, and switching one to hybrid on the Accounts page adds it.
- **Monzo registers its own accounts** on every sync, so a transfer between two Monzo
  connections (a joint account, say) needs nothing from you. It never takes an identifier you
  registered on another account, and it does take back its own account's if you dismissed it.

A record that names no bank account (a broker's deposit, say) can still be the other side of a
transfer, by amount and date, but only if its source marks it as a bank transfer: a card refund
of the same amount never pairs. Transfers are in GBP; Lararium posts no exchange or fee
differences.

### Giving a savings account its main account

A savings account that has no bank account of its own to register (a Revolut or LemFi
savings account whose statements you import, say) can be given a **main account**: on the
Accounts page, pick one in its **Main account** select (a manual account only; a connected
account's connector sets it). The main account is an open account of yours (not the account
itself, and not one the ledger keeps) that has no main account of its own. As for an account
with identifiers, it must be an asset or liability that isn't snapshots-only, so that its
side of a transfer counts. One main account can have several savings accounts, and an
account that is already some account's main account can't be given a main account itself.
A bank transfer of the savings account that names no bank account then names its main account,
so it pairs with the main account's side by amount and date, and Lararium goes through the
whole history at once. Choose **None** to undo it; the history is matched anew.

### The Transfers page

Each transfer is one row, such as "Monzo → Bank A · 100.00 GBP".

- **Needs attention**: transfers Lararium won't settle by itself. It pairs two records only when
  each is the other's only candidate, so the result never depends on which source synced first.
  - *Several candidates*: more than one record could be the other side (two transfers of the
    same amount a few days apart, say). The candidates are listed; **Pair** the right one.
    Identical ones pair by themselves: a transfer split into equal parts (two payments of the
    same amount between the same two accounts on one day, and their two receipts) pairs in a
    fixed order, as any pairing gives the same balances. Where one side's rows name no account,
    they are found by amount and date, like a single one: a payment from someone else of that
    amount on that day can be taken among them until your own arrives, and then they go here.
    A row on a manual account that isn't taken by itself (see *Not listed in full*) is a
    candidate like any other, so identical ones with such a row among them wait here too. On a
    manual account no inferred transaction is posted beside the candidates, which would count
    the money twice if one is the real row: net worth counts the amount in the In transit
    account until you pair.
  - *Amount differs*: the two records name each other's accounts but their amounts differ.
    The page has no **Pair** for them: when both are money records, pair them through the API
    (`POST /api/v1/finance/transfers/{id}/pair` with `{"transaction_id": "<other>"}`; see
    *Records that name no account* below), else Reject the transfer if it isn't one. A row of
    the same amount on a manual account that isn't taken by itself, as under *Not listed in
    full*, is listed too, with **Pair**, and no inferred transaction is posted beside it.
  - *Not listed in full*: the transfer's one candidate is a row on a manual account that lies
    in its window before the first day that account's uploads list in full, so it isn't taken
    by itself (see *Imports and transfers* below). No inferred transaction is posted beside it,
    which would count the money twice if the row is the real one. The account's balance is
    right; net worth counts the amount in the In transit account until the review is paired.
    Upload a statement that lists those days and the two pair by themselves if each is the
    other's only candidate (if another transfer of the same amount competes for the row, both
    are under *Several candidates*), or pair them yourself: the row is listed as a candidate,
    with **Pair**. A transfer settled before history is not under review for it. A transfer
    waiting for a manual account is never *Overdue*: it waits for an upload, not a connection.
  - *Overdue*: the other account has its own connection and hasn't reported its side within 7
    days.

  Until you decide, nothing moves: the balances and net worth stay as they were.
- **In transit**: transfers to or from an account with its own connection, waiting for that
  side to report, with the days so far. Open **Candidates** on one (or on an inferred or
  before-history one under Recent) to see what could be its other side.
- **Suggestions**: unregistered bank accounts (above).
- **Recent** (collapsed): the settled ones, each with its status:
  - *matched*: both accounts' own records;
  - *inferred*: one record, plus the inferred transaction on a manual account;
  - *before history*: the other account's own history already holds the transfer, so nothing is
    posted on it: its connection starts after the transfer, the transfer is at or before its
    opening snapshot, or it falls on days the account's imported statements list or open with;
  - *rejected*.

What the buttons do (each decision is kept across re-syncs):

- **Reject**: this isn't a transfer between your accounts. Its records go back to Unassigned,
  its inferred transaction is removed, and later syncs keep it rejected.
- **Undo** (on a rejected transfer): withdraws the rejection, and the records are matched again.
- **Unpair** (on a matched transfer): these two records are not the same transfer, though each
  may still be one. They are never paired again automatically, and each is matched on its own.
  If that was a mistake, each one's transfer lists the other as an *Unpaired* candidate; Pair it
  to undo. A pair made by a sort code alone has **Reject** instead (**Undo** restores it): neither
  of its records is a transfer without the other, so once unpaired, neither would offer the other
  to pair again. When only the pairing is wrong (one of its records belongs with another), unpair
  it through the API instead (`POST /api/v1/finance/transfers/{id}/unpair`) and pair that record
  with the right one, as *Records that name no account* below describes: Reject would mark both
  records as no transfer, and a rejected record can't be paired.
- **Pair** (on a candidate of the same amount, or an *Unpaired* one; a candidate whose amount
  or currency differs has none on the page, and is paired through the API instead): these two
  records are one transfer. Your choice outranks any other candidate. A candidate is shown in
  its own currency.

**Records that name no account.** When neither record names the other's account (a bank row that
prints only your name and a reference, say), no transfer opens by itself. Enter the other side
by hand on a manual account, then pair the two records through the API:
`GET /api/v1/finance/transactions/{id}/pair-candidates` lists the records that could be its
other side: first those on another account of the opposite and equal amount, then, for a money
record, those in money that differ in currency or in amount within 7 days, marked `differs`
(`currency` or `amount`); each part nearest date first. `POST
/api/v1/finance/transactions/{id}/pair` with `{"transaction_id": "<other>"}` pairs them as one
matched transfer. The hand-entered side must be a transaction of exactly two postings,
the account and Unassigned; otherwise pairing is refused. Unpair undoes it; after that, two records that name no
account have no transfer left, so the way back is pairing them again through this same endpoint
(the other record stays listed as a candidate).

### In transit in net worth

**In transit** is a system account of the asset type, so it counts in net worth. A transfer's
sending side posts to it and the receiving side (its own record, or the inferred one) takes the
money out again. While money is on its way it sits in In transit, so net worth doesn't dip;
with nothing on its way, In transit is 0. If it isn't, the In transit section of the Transfers
page shows what is waiting.

### The overdue alert

With [Feishu notifications](#feishu-notifications) set up, the worker checks every 30 minutes
and sends one message for each transfer that needs your review, or that has been in transit for
more than 7 days; when more than 3 are due at once, it sends one message saying how many
instead. Each transfer is reported once. The defaults (the receiving side may be booked from 1
calendar day before to 5 after the sending side, counted in booking dates, so a statement row
dated Friday pairs with a Monzo payment any time on Wednesday; overdue after 7 days) are in the
`finance.transfers` setting; no page changes them yet. Each is a whole number of days from 1 to
3650, and the two windows together must be shorter than 7 days, so a weekly transfer never pairs
with the next week's.

## The Overview

The Overview shows the dates you pick (a preset, or any two days up to today): net worth and how
much it changed, income, spending and what is left over, bars of both by day, week or month,
spending by category, where your money is, where it went (by payee) and the holdings on the last
day. All of it is in the currency you pick (see [Investment returns and
currencies](#investment-returns-and-currencies)).

**What counts as income and spending.** Money that comes into or leaves your accounts:
everything a transaction posts to an income, expense or equity account, Unassigned included,
except Opening balances. A transfer between your own accounts is neither, nor is a trade, nor a
security arriving from nowhere (a corporate action). Spending the bank marks as not spending
(Monzo's `include_in_spending`) is left out. A category is whatever the source gave; a
transaction without one is Uncategorised. A payment in a currency with no FX rate that day is
left out, and the page says how many.

**Hiding an account.** On Accounts, the eye on an asset or liability account hides it from the
Overview; the ledger and the Accounts page are unchanged. A hidden account counts as someone
else's: its balance is left out of net worth and holdings, and so is money on its way to or from
it in In transit. Money moved between it and an account still shown (a transfer, or a Monzo pot
move) is spending when it leaves and income when it arrives, on the day the shown side moved, so
net worth's change and income less spending agree. The Overview lists these moves per hidden
account, apart from categories and payees.

### Known limits

- Income and spending are read in more than one query. If a sync pairs a transfer between two
  of them, that one load can count the transfer's amount twice; loading the page again shows it
  right. Nothing stored is affected.

## Investment returns and currencies

**Investment returns and FX gains count as income.** Over the dates you pick, what each holding
gained or lost is income, beside interest and dividends. A holding is one instrument in one
account. Its gain is its value at the end, less its value the day before the start, less what
went in or came out in between (a buy, a sale, a transfer, a reward), each valued on its day. So
a buy at the market price adds no gain, a split adds none, a reward is counted once (as reward
income, then only its later moves), and a move between two of your own accounts cancels out.
A security's gain (shares, funds, bonds, coins, stablecoins included) is **Investment returns**.
Cash in a currency other than the one reported in rises and falls with the rate: that is **FX
gains**; cash in the report currency has none. A US share's gain in a GBP report includes the
dollar's move, all of it as investment return. A loss is a negative amount and lowers income;
the Overview shows it below the other categories in the spending colour. Nothing is stored:
every figure is computed when a page asks for it.

For example (invented figures): 10 shares are worth £1,000 the day before the start; you buy 5
more for £510; at the end the 15 are worth £1,560. The range's return is 1,560 − 1,000 − 510 =
£50.

**Trade fees come off returns, not spending.** A fee posted in the same transaction as a trade
(IBKR's commission, Trading 212's fees on an order, Binance's spot commission, often paid in
BNB) is not spending. It is taken off the traded holding's gain, so a return is net of its fees,
and the Income and Investments pages show the fees as their own figure. Had the buy above
carried a £2 commission, the return would be £48 and spending would not change. Other fees stay
as they were: a bank's fee or a currency conversion's fee is spending, and a coin paid as a
withdrawal or network fee is its own part of the reconciliation line below.

**The Investments page.** The fourth tab under Overview. For the dates and currency you pick it
lists each holding, grouped by account or by kind (shares, ETF, crypto, cash and so on), with
its quantity, cost, value, gain since bought (amount and percentage), gain over the range (the
number the Income page counts, when no price or rate is missing) and fees; then every sale in the
range with its proceeds, cost, realised gain and fees. Cash is listed with its FX gain only. An account in snapshots mode (the
MoneyFarm ISA) is not listed: it reports balances, not trades, so it has no cost and no gain.

**Average cost.** A holding's cost is its average cost, replayed from every posting since the
ledger's first day, oldest first. A buy adds its price and its fee. A sale takes the average cost
of what it sold; its realised gain is the proceeds, less its fee, less that cost. A move in kind
between your own accounts carries its average cost with it. A reward comes in at its income
value. A split changes the quantity, not the cost. Costs are in the report currency at each
event's day, so switching currency recomputes them. For example (invented figures): buy 10 at
£100 and 10 at £120, without fees, and the average is £110; sell 5 at £130 with a £1 fee, and
the realised gain is 650 − 1 − 550 = £99, leaving 15 at a cost of £1,650.

**Unknown cost.** Some quantity arrives without a price paid: an opening balance, a security
moved in from outside your accounts, quantity a hybrid account's snapshot adds, and the new
shares of a Trading 212 acquisition (Trading 212 books each fill as its own transaction, so
nothing carries the old shares' cost to the new ones). That part is of unknown cost. The page
gives the figures of the rest with a mark (*) and says how much is unknown, or shows "unknown"
when all of it is; a sale from such quantity shows its cost and realised gain the same way. The
totals do the same: their value is every holding's, while their cost and gain since bought are
the known part's, marked, and the page says what that part is worth.

**The reconciliation line.** Net worth's change over the range is income less spending, plus the
parts that are neither. The Overview shows them, when not zero, in one line under income and
spending ("Net worth also changed by"):

- **Moved in kind**: securities arriving from or leaving to outside your accounts, at market
  value. An opening balance inside the range counts here: it is where history starts.
- **Coins spent on fees**: a coin paid as a withdrawal or network fee, at market value.
- **Unexplained**: a hybrid account's snapshot that differs from its postings, valued on the
  snapshot's day and never counted as a gain; and the change of an account in snapshots mode
  (MoneyFarm) less the money moved in or out of it. Money eToro Money moves to or from MoneyFarm
  is a move between your own accounts; money reaching MoneyFarm any other way (a bank transfer
  straight to it) shows as spending and as unexplained.
- **Not counted as spending**: money leaving that the bank marks as not spending.

Amounts without a price or an FX rate are left out, and the page says how many.

**The currency picker.** The Overview, Income, Spending and Investments pages each have a
Currency picker listing the ledger's currencies, and every figure is then computed in the one
picked, with the ECB's rates for each day. It starts on the reporting currency setting and never
changes it. The pick is kept in this browser and in the page's address (`?currency=USD`), so a
link opens in the same currency; a link's currency becomes the pick for the other tabs too (a
code that is no currency of the ledger is ignored). A day
without a rate for a currency leaves its amounts out, as a missing price does.

### Known limits

- A daily breakdown (`bucket=day` on `/finance/cash-flow` and `/finance/income`) covers at most
  366 days. The pages break down by day only up to about six weeks.
- Average cost is the only method: no FIFO, and no tax figures (no same-day or 30-day matching,
  no capital-gains summary).
- A holding missing a price or rate on a day is left out of the gain of each period that day
  bounds: the Income page's periods (days, weeks, months), the whole range on the Investments
  page. So the two can differ, either way: a holding bought before its first price shows a
  gain on the Investments page while the Income page leaves out its periods until then, and one
  priced only from mid-range is left out of the Investments range while the Income page counts
  its later months. Each page counts what it left out as missing.
- An IBKR corporate action whose rows are booked on different days, with the range ending between
  them, shows a loss in that range that the next range gives back: a range counts only the rows
  booked by its end. A trade of its shares between those days can show a different cost once
  the range covers the later rows, since the cost pools take the whole action on its first day.

## Connecting Interactive Brokers

Interactive Brokers (IBKR) is a connector: the `worker` syncs it through IBKR's Flex Web
Service, which returns a statement you define once as a Flex query. It only reads. Fetched
statements are kept as documents in the `documents` volume, which the `worker` mounts like
the `api`; after upgrading, run `make up` so the worker gets it.

### 1. Create the Activity Flex Query

In Client Portal open Performance & Reports, then Flex Queries, and create an **Activity Flex
Query**:

- Select **all accounts** (a query for one account misses the others).
- Format **XML**, date format `yyyyMMdd`, time format `HH:mm:ss TimeZone`, separator `;`.
- Set **Include Currency Rates**, **Include Audit Trail Fields**, **Include Offsetting
  Trade/Cancel Pairs** and **Breakout by Day** to Yes.
- Tick **every section, with every field and option**. Lararium stores every field IBKR
  sends, typed. The personal fields (name, addresses, email, date of birth, beneficiaries,
  account representative) are optional: if you tick them they are stored too, and are never
  shown in logs, warnings or notifications.
- The period doesn't matter: Lararium sends its own dates.

Save it and note the **query ID**.

### 2. Create the token

Under Flex Web Service Configuration, enable the service and generate a token. Choose a
validity of up to one year. An IP restriction is optional; leave it blank on a dynamic home
IP. **Note the expiry date**: IBKR has no API for it, so you give it to Lararium, which
reminds you 14 days before. Generating a new token invalidates the old one.

### 3. Add the connection

On Connections choose **Add Interactive Brokers** and enter a display name, the token, its
expiry date and the query ID. Each IBKR connection shows its token expiry date (highlighted
within 14 days) and has **Update token** (enter the new token and expiry date; leave the query
ID empty to keep the current one) and **Upload a Flex statement** (below).

The worker syncs daily after 06:00 Europe/London, and on **Sync now**. The first sync
fetches up to a year, then earlier years back to the account's opening, as far as IBKR
serves them; **Sync now** follows the same rule. Each IBKR account becomes an account in
Lararium, with its tax wrapper (ISA or GIA) set from IBKR's account type.

### Transfers with Monzo

Register IBKR's receiving bank account (sort code and account number, as Monzo shows it) on
the IBKR account, as in [Registering identifiers](#registering-identifiers), so Monzo
payments pair with IBKR deposits. If IBKR pays you from a different account it shows in
Suggestions. Transfers between your IBKR accounts pair automatically.

### Reconciliation warnings

After each sync or upload Lararium compares its records with IBKR's own report of positions
and cash, for each account on the latest day IBKR reported them.

- **"IBKR ···1234 SYMBOL differs from IBKR's report on DATE by AMOUNT"** means Lararium's
  records don't add up to what IBKR reports: a record type not handled yet, or a correction
  by IBKR. Lararium never corrects it silently. A difference on an earlier day of a sync is
  sent as a notification only.
- **A failed sync** shows its reason on the connection, such as a field to select in the
  Flex query.
- **"IBKR flagged: …"** names a section or field Lararium doesn't type yet.

### Closed accounts

The Flex Web Service can't select a closed account (a closed ISA, say). Fetch its statement
by hand:

1. In Client Portal, open the account selector's filter, choose Account Status, then Closed,
   and select every account.
2. Run the Flex query: Run, format XML, with a period covering the closed account's life. IBKR
   may generate it in the background (Batch Flex Queries); download it when ready.
3. Once the connection's first sync has finished, choose **Upload a Flex statement** on the
   IBKR connection on Connections and upload the XML (up to 64 MiB). Run it after the latest
   sync: an older file's copy of a row IBKR has since corrected would undo the correction.

## Connecting Trading 212

Trading 212 is a connector: the `worker` syncs it every 30 minutes (and on **Sync now**)
through Trading 212's public API. It only reads: it sends only GET requests, and only to
Trading 212. One connection is one account, so an Invest account and a Stocks ISA are two
connections, each with its own key.

### 1. Create the key

In the Trading 212 app open Settings, then API (Beta), and create a key for the one account
you are connecting.

- Tick the read permissions. Lararium needs `account`, `portfolio`, `metadata`,
  `history:orders`, `history:dividends` and `history:transactions`, and uses `orders:read`
  (pending orders) and `pies:read` (pies) when you tick them; without those two it skips that
  part and says so once in a "Trading 212 flagged: …" warning.
- **Leave `orders:execute` and `pies:write` off.** Lararium never sends anything but a read,
  and a key without them can't place an order or change a pie even if it leaked.
- Note the API key and the API secret. Trading 212 fixes a key's permissions when it is
  created, so if a needed one is missing, the connection asks for new keys: create a new key
  with it ticked.

### 2. Add the connection

On Accounts → Add account, pick **Trading 212 Invest** or **Trading 212 Stocks ISA**, enter a
display name, paste the API key and API secret, and choose **Add Trading 212**.
Lararium checks the key with Trading 212 first, and refuses a key whose account is already
connected.

The connection creates one account, `Trading 212 Invest ···1234` or `Trading 212 ISA ···1234`
(the last four digits of Trading 212's account id; you can rename it), with its tax wrapper
(GIA or ISA). Into it go your orders (each fill, with its taxes and fees), dividends,
deposits, withdrawals, fees and interest, and each held instrument's price on every sync. The
first sync reads the whole history; later syncs read what is new, and once a week the whole
history again. A long history is read over several syncs, at most 50 pages of each history
a sync. If Trading 212 rejects the key later, the connection says so: **Update keys** takes a
new pair. A disabled connection comes back the same way: **Update keys** checks the new pair
with Trading 212 as adding does (the same account) and makes it healthy again.

### The CSV export (optional)

Everything works without it. Trading 212's CSV export (in the app, under History) has a few
details the API doesn't return, such as a card deposit's transaction id in its Notes. To add
them, choose **Upload Trading 212 export (CSV, optional)** on the connection, after its first
sync has finished (up to 16 MiB). The file must be this connection's account's.

The export is stored in full, every column typed, and each row is attached to the API's record
with the same ID: it enriches that record and doesn't post it again. A deposit or withdrawal
the API hasn't listed posts from the export. Rows of any other kind (trades, dividends,
interest) are stored and flagged but not posted: the API posts those, and how their rows match
the API's has not been seen yet. If the export and the API state an amount, a currency or a
booking date differently, Lararium opens a [review item](#review-items).

The export's `Notes` also say which kind of movement a deposit or withdrawal is, and the record
takes that as evidence (see [Transfers](#transfers) below): empty Notes mean a move from or to
another of your Trading 212 accounts, `Transaction ID: …` an external deposit, and `Sent to Bank
Account …` a withdrawal to that bank account. Notes of another form refuse the file, naming the
row's line and the rule, never its value. A record the export doesn't cover (API only) has no
such evidence. An upload that brings Notes later re-pairs the records it changes.

A warning that Lararium's cash differs from Trading 212's report, raised before an upload,
stays until the next sync checks again, even when the upload supplied the missing record.

### Cash ISA (no API)

A Trading 212 Cash ISA has no API. Add it as an account of its own, then upload the CSV from the
app's History page: on Accounts → Add account pick the **Trading 212 Cash ISA** tile and upload
the History CSV there (the upload uses the ready profile itself). Give the account's opening
date in the form's **Opened on** field: an export from that day then speaks for the days before
it too, so a deposit on the day the account opened pairs with your bank's payment. Each export
must start on the account's first day or on a day an earlier upload covers. Keep the export's file name as Trading
212 gives it (`from_<YYYY-MM-DD>_to_<YYYY-MM-DD>_….csv`): it carries the period the export lists,
every day of it in full but the last, which the export may have been taken partway through. A
renamed export lists in full every day from its first row's to the day before its last row's,
and its upload warns that the file name gives no period. Interest rows import as ordinary rows
until their `Action` is known.

The History CSV's `Notes` say which kind each `Deposit` or `Withdrawal` is, and the ready
profile reads them (its `family_notes` option, see [Profiles](#profiles)): empty Notes are a
move from or to another of your Trading 212 accounts, `Transaction ID: …` a deposit from
outside, `Sent to Bank Account …` a withdrawal to that bank account (its sort code and
account number are read, so it names your own account there and pairs with that account's
receipt). A row with Notes of another form is an error and blocks the batch, so a change in
Trading 212's wording is seen at once. A batch committed before Lararium read the Notes has no such evidence on its rows (they
pair by the two-minute rule meanwhile, see [Transfers](#transfers)): roll each back and upload
its file again from the account's **Upload file** tile.

Adding a family account (or giving one its type) with no history listed from its opening makes
matched Invest to Stocks ISA moves come apart, to Unassigned, until that account's file from its
opening is uploaded.

### Transfers

- **Card or Apple Pay deposits from Monzo.** Monzo files a card top-up as a card payment to
  Trading 212's merchant, not as a bank transfer. Register that merchant once to your Trading
  212 accounts, and each such payment then pairs with the Trading 212 deposit of the same
  amount made within two minutes of it. This is in the API only for now. Once Monzo has
  synced a payment to a merchant whose website is on `trading212.com`,
  `GET /api/v1/finance/transfer-suggestions` lists it (kind `card_merchant`, with its
  `merchant_id` and the Trading 212 accounts it can pay into, `account_ids`). Register it
  with `POST /api/v1/finance/accounts/identifiers/card-merchants` and
  `{"merchant_id": "<merchant_id>", "account_ids": ["<account id>"]}`, naming every Trading
  212 account you top up by card (Invest and ISA share one merchant). Lararium then goes
  through the whole history. If it isn't yours,
  `POST /api/v1/finance/transfer-suggestions/card-merchants/dismiss` with
  `{"merchant_id": "<merchant_id>"}` drops it.
- **Bank transfer deposits** name no account on the Trading 212 side, so they pair with your
  bank's payment by amount and date when it is the only candidate (as in [Registering
  identifiers](#registering-identifiers)). When two candidates fit (two accounts receiving
  the same amount close together, say), the transfer waits under Needs attention on the
  Transfers page: **Pair** the right one.
- **Bank top-ups to a payee shared by several accounts.** If your bank pays Trading 212 Invest,
  Stocks ISA and Cash ISA through one bank account (one sort code and account number), the
  payment doesn't say which of them it went to: its payment reference isn't fixed, so it can't
  tell them apart. Register the bank account once as held by all of them, in the API only, with
  `POST /api/v1/finance/accounts/identifiers/holders` and `{"kind": "uk_bank_account",
  "value": "<sort code> <account number>", "account_ids": ["<account id>", ...]}`
  (placeholders; use what your banking app shows, the sort code as in 11-22-33 or 112233). One
  call replaces its whole set of holders, and an empty `account_ids` list removes them. A bank
  account is either registered to one account (as in [Registering
  identifiers](#registering-identifiers)) or held by several, never both; while it has holders
  it is no suggestion and can't be dismissed. Lararium then goes through the whole history: a
  bank transfer to that payee pairs with the one deposit of the same amount in its window on
  any of the holder accounts that may be a bank transfer (one marked as such, or, on Trading
  212 Invest, Stocks ISA and Cash ISA, one naming nobody; a Trading 212 dividend, fee,
  interest payment or order fill is never one). It never pairs with a record on an account outside the
  holders, even one naming your bank account. Until it pairs, the payment stays on
  Unassigned. When it can't pair (deposits on two of the holders fit, or the only one is
  refused by the coverage check, which asks it of every manual or imported holder: the real
  deposit may be on any of them, hidden in its opening), no transfer is opened and nothing prompts you: the payment
  shows only on Unassigned, like an unpaired card payment, and a held payee is never settled
  before history or given a placeholder. Find such a payment on Unassigned and pair the right
  one by hand (`GET /api/v1/finance/transactions/{id}/pair-candidates`, then `POST
  /api/v1/finance/transactions/{id}/pair`, as for records that name no account, above). Card
  top-ups still pair by the card rule above, and card evidence comes first: a deposit that has
  a card-payment candidate is not paired as a bank transfer by its account's funding. A pair
  made this way shows **Reject** on the Transfers page, not Unpair, like a card pair: neither
  record is a transfer without the other. A transfer between your Trading 212 accounts names
  their family, not the payee, so it is never taken as such a top-up (see below), and neither
  is a deposit that is its other side.
- **Between your Trading 212 accounts.** A Trading 212 TRANSFER names no account on the other
  side, so the accounts of the Trading 212 family (Invest, Stocks ISA and Cash ISA, however
  many you have added, whatever their status) jointly hold one identifier and the TRANSFER names
  it. It then pairs only within the family, by amount, when it is the only candidate and both
  sides have a time within two minutes of each other (Trading 212 books both sides of a move in
  the same second), and is never taken as a bank top-up or a card payment. The other side is
  another TRANSFER (the API's), or a Cash ISA row its Notes say is a move within the family
  (empty Notes, see the export and the Cash ISA above), or a row naming nobody read without
  Notes. A deposit or withdrawal in the API is never a move's other side, even seconds from
  one: its type says the money came from or went outside, unless its export row's empty Notes
  say otherwise. So it still pairs with your bank's payment, and a withdrawal made right after
  a move pairs with its bank receipt. When several same-amount candidates fit, the one within
  two minutes of the other is taken, so repeated top-ups of the same amount pair one by one;
  equal moves out of two accounts into the Cash ISA pair with its identical rows in time
  order. What can't be told apart waits under Needs attention or on Unassigned: pair it by
  hand. A move whose counterpart may be in a manual account's unlisted days isn't taken by
  itself: upload that account's file for those days. A move whose other side is more than two
  minutes away doesn't pair by itself, Notes or not: pair it by hand. A withdrawal to your card
  (Apple Pay) arrives on Monzo hours later as a refund from another merchant id, so it doesn't
  pair by itself either: pair it by hand. Adding an account of the family, giving one its type
  or clearing it, re-checks the transfers at once.

### Warnings

- **"Trading 212 ISA ···1234 SYMBOL differs from Trading 212's report on DATE by AMOUNT"**:
  after each sync Lararium compares each instrument's quantity and the cash with what Trading
  212 reports, and never corrects a difference silently.
- **"Trading 212 flagged: …"** names a field, a value or an instrument type Lararium doesn't
  handle yet, a permission not ticked, or a history page Trading 212 stopped serving. Each is
  sent as a notification once.

## Connecting eToro

eToro is a connector: the `worker` syncs it every 30 minutes (and on **Sync now**) through
eToro's public API, and you add eToro's account statements to it by hand. It only reads: it
sends only GET requests, only to eToro, and refuses a key that isn't read-only.

### 1. Create the key

In eToro open Settings, then Trading, then API Key Management, and create a key with
Environment **Real** and Permission **Read**. Note the Public API Key and the User Key.
Lararium reads the key's scopes when you add it and at the start of every sync: if any of them
is not a read scope, the key is refused ("This eToro key can trade or move money. Create a key
with Read permission.") and nothing else is fetched. A key that reports no scopes at all is
refused too, with "This eToro key reports no permissions. Create a key with Read permission."

### 2. Add the connection

On Connections, under **Add eToro**, enter a display name, the Public API Key and the User
Key, and choose **Add eToro**. One connection holds all of an eToro user's accounts; a second
connection for the same user is refused. The first sync creates a separate account for each:

- **eToro Trading** (broker, GIA): your stocks and ETFs, each open and close, and their prices.
  Its other cash movements come from your statements (step 3).
- **eToro Money GBP** (bank; one per eToro Money currency account): its card payments, bank
  transfers and transfers to and from eToro Trading.
- **MoneyFarm ISA** (snapshots): its balance as eToro reports it on each sync. eToro's API
  gives no MoneyFarm holdings or transactions.

If eToro rejects the keys later, the connection says so: **Update keys** takes a new pair.
A disabled connection comes back the same way: **Update keys** checks the new pair as adding
does (read-only, the same eToro user) and makes it healthy again.

### 3. Upload your statements

eToro's API gives the trades, but not the other cash movements on the Trading account: fees
(overnight, SDRT, withdrawal), taxes, dividends, interest, transfers to and from eToro Money,
and withdrawals. Those come only from eToro's account statement. Without statements they are
missing, and Trading's cash won't match eToro's.

1. In eToro's web app open Portfolio, then History, then Account Statement, choose the
   period, and download it as Excel (xlsx).
2. Once the connection's first sync has finished, choose **Upload eToro statement (xlsx)** on
   the eToro connection and upload it (up to 16 MiB, and at most 100,000 cells: a statement
   too large is refused; download a shorter period instead).

- **The first statement must start on or before the day you opened the account** (the
  statement's Date Created). A later start is refused, naming that day, so that the API and
  your statements together cover the account's whole life.
- A statement must be the connection's: its username and currency must be the eToro user's
  and the Trading account's.
- Statements may overlap: a row two of them share is written once. A statement that ends part
  of the way through a day (one downloaded on its end day) doesn't cover the rest of that day,
  so start the next one on that day.
- Statement times are read as UTC.

**"eToro Trading: upload an eToro statement covering YYYY-MM-DD onward"** is shown on the
connection, and sent once, when Trading's cash differs from eToro's and the reason is likely
something only a statement has: a transfer with eToro Money, or fees or dividends on a
position, after the latest statement. Download a statement starting on or before that date
and upload it.

### Transfers

- **eToro Money ↔ eToro Trading** (GBP ↔ USD) pair by themselves, with the conversion fee the
  statement shows, when both sides name each other and are within two minutes of each other
  (eToro stamps both with one clock). Until a statement brings the Trading side, the eToro
  Money side waits in In transit, so net worth doesn't dip.
- **Monzo ↔ eToro Money.** eToro's API doesn't give eToro Money's own sort code and account
  number. Register them (as eToro shows them) on the eToro Money GBP account, by hand or from
  Suggestions once Monzo has paid them, as in [Registering
  identifiers](#registering-identifiers); Monzo's payments then pair with eToro Money's.
- **Records that differ in currency or amount** (a withdrawal from eToro Trading in USD that
  your bank receives in GBP, say) never pair by themselves. Pair them through the API, as in
  [Records that name no account](#the-transfers-page): `POST
  /api/v1/finance/transactions/{id}/pair` with `{"transaction_id": "<other>"}` accepts two
  money records of opposite directions that differ in currency (the difference is the
  exchange rate) or, in one currency, in amount (the difference is posted as a fee).
  `GET /api/v1/finance/transactions/{id}/pair-candidates` lists them, marked `differs`. Two
  records in different currencies whose connector states a fee that can't fit the conversion
  can't be paired: the only choice is Reject.

### Warnings

- **"eToro Trading SYMBOL differs from eToro's report on DATE by AMOUNT"**: after each sync
  and upload Lararium compares each account's positions and cash with eToro's own report,
  and never corrects a difference silently.
- **"eToro Trading could not be reconciled"**: Lararium couldn't compare (before eToro has
  reported the balances, say); the previous check's warnings stay.
- **"eToro flagged: …"** names a sheet, a column, a field, a value or a type Lararium doesn't
  handle yet. Each is sent as a notification once.

### Review items

When eToro's API and a statement, or Trading 212's API and its export, state one fact
differently, Lararium opens a review item, keeps both values, posts the API's value, and
sends one notification, such as "eToro: eToro's API and statement disagree on close of position
···1234 (cash); they are resolved through the API (README: Review items)". A notification that
fails to send is sent with the next sync. For eToro the fact is the units, the cash, the
profit or the booking date of an open or a close; for Trading 212, the amount, the currency or
the booking date of a deposit or withdrawal.

There is no screen for them yet; use the API from a device on your tailnet.
`GET /api/v1/connections/<id>/reviews` lists the connection's items, open ones first, each
with both values. `POST /api/v1/connections/<id>/reviews/<review id>/resolve` with
`{"take": "api"}` or `{"take": "statement"}` (for Trading 212, `statement` is the export)
settles one: the value you take posts at once and stays across later syncs. If either source
later changes its value, the item opens again; one whose sources come to agree closes by
itself.

### Known limits

- No CFDs, leverage or copy trading: such positions are flagged and not posted.
- No MoneyFarm holdings or transactions, only its balance.
- eToro's fees, taxes and dividends come only from statements.
- An eToro instrument you only ever held before connecting (opened and closed, never held at a
  sync) gets its currency from a statement: until one covers it, its trades are flagged and not
  posted.
- Statement times are taken to be UTC. That is confirmed for winter only (when UTC and UK
  time agree). If summer statements turn out to be in UK time, events that come only from a
  statement would be an hour off; a review item appears only when that hour moves a trade to
  another date.
- Trading 212's signs (of withdrawals, fees, transfers, an order's taxes and net value) and
  its export's trade rows haven't been checked against a real trade yet.
- If Trading 212 changes a record and later changes it back (a deposit stated as 10, then
  20, then 10 again), Lararium posts 10; but when a new version of Lararium rebuilds the
  connection's transactions, it posts the version in between (20).
- Card deposits pair only with records of connector accounts, never with a manual or imported
  one.
- A card payment pairs with any record of the merchant's account that names no other account
  and has the same amount within two minutes of it. So a payment exactly equal to an
  interest credit in that time would pair with it.
- Closing a Trading 212 account keeps it registered to its card merchant, so its past card
  deposits stay paired; no new one pairs into it. Removing it from the merchant's accounts
  unpairs them.
- A long history is read over several syncs: Trading 212 at most 50 pages of each history a
  sync, eToro at most 50 order lookups a sync (a closed trade waits for its lookup, or for a
  statement that covers it).
- Between Monzo's sync and Trading 212's, a card deposit shows as spending on Unassigned and
  net worth dips by it, until both sides are in.
- Lararium knows only the accounts added to it. With a Trading 212 account you haven't added (a
  SIPP, a Crypto account, a Cash ISA) and exactly one other added, a move to it is named as
  that other account's.
- A move naming several accounts that can't pair (several candidates, none, or refused by the
  coverage check) opens no transfer and no review item: it shows on Unassigned, as a
  shared-payee payment does.
- A Cash ISA row read without Notes and a same-amount real top-up within two minutes of a move
  on another account of the family would be taken as that move's side. To correct it, roll back
  that batch and upload its file again from the account's **Upload file** tile (an upload while
  the old batch stands skips its rows as duplicates).
- An Invest↔Stocks ISA move is taken to be a TRANSFER on both sides, as every move to and from
  the Cash ISA is; Trading 212 doesn't document it. If its receiving side were a deposit, the
  move would pair with nothing until an export upload's empty Notes name the family.
- Trading 212 doesn't document what TRANSFER covers. If an ISA transfer in from another provider
  were one, it would name the family wrongly and pair with nothing (or, with one other account of
  the family, await a record there and go overdue); reject it. Not seen.
- Adding a family account (or giving one its type) with no history listed from its opening makes
  matched Invest to Stocks ISA moves come apart, to Unassigned, until that account's file from
  its opening is uploaded.

## Connecting Binance

Binance is a connector: the `worker` syncs it through Binance's REST API with a key that can
only read. It never trades, transfers, subscribes or withdraws: the client only sends queries.
Each Binance wallet with a balance becomes an account in Lararium whose balance is what
Binance reports, and the records Binance lists (deposits, withdrawals, trades and so on)
explain how it got there.

What Lararium reads from Binance:

- **Wallets.** Each wallet with a balance is an account named "Binance <wallet>" that holds,
  per asset, what Binance reports:
  - Spot (`spot-account`), Funding (`funding-asset`) and Earn (Binance's wallet list);
  - Cross Margin and Isolated Margin (`margin-account`, `margin-isolated-account`): each
    asset's net quantity, so a borrowed asset is a negative holding (Isolated Margin sums its
    pairs per asset);
  - USDⓈ-M and COIN-M Futures (`um-account`, `cm-account`): each asset's wallet balance plus
    its unrealised profit, reconciled on the wallet balance alone;
  - Options (`opt-account`): each asset's equity in the options margin account, reconciled on
    the margin balance alone;
  - Crypto Loans (`loan-flexible-ongoing`, `vip-loan-ongoing`): the debt of the ongoing loans,
    a negative holding (a liability);
  - Portfolio Margin (`pm-balance`, with `pm-account` stored), while Binance's account
    information says it is on: each asset's wallet balance less what it borrowed and the
    interest on it (a borrowed asset is a negative holding) plus its unrealised USDⓈ-M and
    COIN-M profit, reconciled without the unrealised profit. Its records are not posted. It
    takes the place of Cross Margin and the two futures wallets, so those are not asked while
    it is on and report nothing; the sync that sees it off asks them again and Portfolio
    Margin reports nothing. An asset is never counted on both sides: the switch shows as
    reconciliation differences.
  - Trading Bots and Copy Trading, from Binance's wallet list. Binance lists no records for
    them, so each change of theirs shows as a reconciliation difference.
  - Pending redemptions: what a redemption Binance pays out later has bought, until it arrives
    on Spot.

  A product the account does not have (a margin account Binance says it has not created, an
  account without options) is skipped. Any other wallet with a balance in Binance's wallet
  list is counted from that list, per asset, and flagged by name, and still gets an account;
  one whose balance is not zero but which lists no asset is flagged by name.
- **Fiat on Binance** (an asset Binance marks as legal money, such as EUR) is the currency
  Lararium already has. If Lararium has no currency with that ISO 4217 code and no instrument
  for the code exists yet, the asset is not counted: the connection is flagged with the code,
  its balance is left out and its records are kept but not posted. A code that already has an
  instrument (it counted as crypto before Binance marked it legal money, or through another
  connection) keeps being counted on it. The other side of a trade in it is not posted either: after the
  account's earliest report it shows as a reconciliation difference, and before that it is
  inside that asset's opening adjustment. To count the currency, add it on the Instruments page
  (kind Fiat, the ISO code as its symbol): later syncs count its balance and the records they
  fetch. Its balance first shows as a reconciliation difference, because the earlier reports
  counted it as nothing; the records kept before are posted only when Lararium next replays
  its records (a new normaliser version) or when Binance changes them. If a crypto instrument
  for that code already exists when you add the currency, the asset is the currency from then
  on: at the next report the crypto instrument reads 0 and the currency the amount, two equal
  and opposite reconciliation differences that stay open, and the earlier postings stay on the
  crypto instrument until Lararium replays its records.
- **Records.** Every record type Binance's read API documents is fetched and stored with one
  typed column per field, and posted where it moves a balance:
  - Deposits and withdrawals (`deposits`, `withdrawals`; a withdrawal's fee is its own
    posting), spot trades (`my-trades`), convert (`convert`) and asset dividends
    (`dividends`). The travel-rule deposit and withdrawal histories (`travel-deposits`,
    `travel-withdrawals`) are stored and linked to the deposit or withdrawal they describe,
    never posted a second time.
  - Wallet-to-wallet transfers (`universal-transfer`): each is one transaction on the two
    wallets' accounts, never a transfer in transit. Transfers to and from isolated margin are
    asked once per isolated pair the account has. A transfer that another history also lists
    (a margin transfer, or a futures income or options bill row of type `TRANSFER`) is posted
    once.
  - Dust conversions into BNB (`dust`), with the service charge as a fee, and Cloud Mining
    payments and refunds on Spot (`cloud-mining`).
  - Flexible and locked Simple Earn and on-chain yields (`earn-flexible-subscriptions`,
    `earn-flexible-redemptions`, `earn-flexible-rewards`, `earn-locked-subscriptions`,
    `earn-locked-redemptions`, `earn-locked-rewards`, `onchain-subscriptions`,
    `onchain-redemptions`, `onchain-rewards`): moves between a wallet and Earn, and rewards as
    income. Their positions and accounts (`earn-flexible-position`, `earn-locked-position`,
    `earn-account`, `onchain-locked-position`, `onchain-account`) and the flexible collateral
    record (`earn-flexible-collateral`) are stored only. Every reward Binance paid out as an
    asset dividend is posted once, as the dividend.
  - BFUSD and RWUSD (`bfusd-subscriptions`, `bfusd-redemptions`, `bfusd-rewards`,
    `rwusd-subscriptions`, `rwusd-redemptions`, `rwusd-rewards`, `bfusd-account`,
    `rwusd-account`), ETH and SOL staking (`eth-stakes`, `eth-redemptions`, `wbeth-wraps`,
    `wbeth-unwraps`, `sol-stakes`, `sol-redemptions`, `sol-boost-rewards`,
    `eth-staking-account`, `sol-staking-account`, `sol-unclaimed-rewards`): swaps on Spot
    between the asset and its token. A redemption that Binance pays out later waits on a
    "Binance Pending redemptions" account until it arrives. WBETH and BNSOL rewards
    (`wbeth-rewards`, `bnsol-rewards`) accrue inside the token's rate and are stored only.
  - Soft Staking (`soft-staking-rewards`, `soft-staking-list`): rewards on Spot.
  - Dual Investment and Discount Buy (`dci-positions`, `discount-positions`, `dci-accounts`,
    `discount-accounts`): the invested asset moves to Earn and leaves it when the position
    settles. Binance does not say what a position settles into, so what arrives on Spot shows
    as a reconciliation difference.
  - Crypto loans, flexible and VIP (`loan-flexible-borrows`, `loan-flexible-repays`,
    `loan-flexible-ltv-adjustments`, `loan-flexible-liquidations`, `vip-loan-repays`,
    `vip-loan-interest`, `vip-loan-requests`, `vip-loan-collateral-account`): a borrow moves
    the coin to Spot against the debt and a repay moves it back; a VIP repay's interest is a
    fee. Binance lists no interest for a flexible loan, so the growth of its debt between two
    reports that no record explains is posted as its interest. A liquidation sells the
    collateral from Earn. A loan's records never move its collateral: it stays in the wallet
    Binance reports it in.
  - Margin, cross and isolated (`margin-trades`, `margin-transfers`, `margin-borrow-repay`,
    `margin-interest`, `margin-capital-flow`, `margin-liquidations`, `margin-small-liability`,
    `margin-liquidation-loan`, `margin-liquidation-loan-repays`): a margin trade is posted as
    a spot trade on its wallet; interest and the liquidation fee are fees. Borrowing and
    repaying change no net quantity and are stored only, as are the capital flow, forced
    liquidations, small liability exchanges and the liquidation loan.
  - USDⓈ-M and COIN-M futures (`um-income`, `um-trades`, `um-balance`, `um-positions`,
    `um-exchange-info`, `cm-income`, `cm-trades`, `cm-balance`, `cm-positions`,
    `cm-exchange-info`): every income row is posted against Unassigned (commissions, funding
    and insurance clearance paid as fees) except a transfer. Trades (fetched for the symbols
    the income history names) and positions are stored only; a contract is never an
    instrument. Each futures host's request limit is read from its own exchange information.
  - Options (`opt-bill`, `opt-trades`, `opt-exercises`, `opt-positions`,
    `opt-exchange-info`): every bill row is posted against Unassigned (fees paid as fees)
    except a transfer. Trades (fetched for the symbols the bill names), exercises and
    positions are stored only; a contract is never an instrument. The options host's request
    limit is read from its own exchange information.
  - Fiat by bank, card purchases and sales, P2P, Pay and rebates (`fiat-orders`,
    `fiat-payments`, `c2c`, `pay`, `rebate`): a fiat deposit or withdrawal is a transfer
    between your bank and "Binance Spot" (see [Fiat deposits from your
    bank](#fiat-deposits-from-your-bank)); a card purchase is the fiat arriving from the card
    and its swap for the crypto, with the fee (one paid from the cash balance is the swap
    only); a P2P order is the same on "Binance Funding", at its unit price. Only completed
    ones are posted. A Pay transaction moves what it paid or received on each wallet it drew
    on (a combined payment on several) against Unassigned; a rebate is income on Spot, posted
    once when an asset dividend paid it. Binance serves rebates from 10 June 2020 only, which
    makes the first sync about 7 minutes longer. With a margin account, the borrow and repay
    history is served in 6-day windows back to 2017: about 1,150 more requests on the first
    sync (roughly 2 minutes), and as many again for each isolated margin pair. Each sync also
    asks transfers between two isolated pairs once per ordered pair of pairs, N × (N − 1)
    requests for N pairs.

Checked against a real account: the key check and HMAC signing on `api.binance.com`,
`fapi.binance.com` and `dapi.binance.com`; the Spot and Earn balances; deposits, withdrawals,
spot trades, convert, asset dividends and flexible Earn, including exact Spot reconciliation
and a reward paid out as a dividend.

Built from Binance's documentation, not yet seen on a real account (the first real record of
each is checked against its reconciliation, and a wrong rule is corrected then):

- the Funding, Cross Margin, Isolated Margin, USDⓈ-M and COIN-M Futures, Options, Crypto Loans
  and Portfolio Margin balances, and the wallet list's detail of Trading Bots and Copy Trading;
- wallet-to-wallet transfers, dust conversions, Cloud Mining and the travel-rule histories;
- locked Simple Earn, on-chain yields, the flexible collateral record, BFUSD and RWUSD, ETH
  and SOL staking (WBETH and BNSOL included), Soft Staking, Dual Investment and Discount Buy;
- crypto loans, flexible and VIP;
- every margin, futures and options record, and Portfolio Margin's switch;
- fiat by bank, card purchases and sales, P2P, Pay and rebates;
- HMAC signing on the options and Portfolio Margin hosts (`eapi.binance.com`,
  `papi.binance.com`), and Ed25519 signing;
- which wallet each of these records lands in.

### 1. Create a reading-only API key

On Binance, create an API key with only **Enable Reading** ticked. Lararium checks the key's
permissions at the start of every sync: any other permission that is on, known or unknown,
makes the sync refuse the key, and a key without **Enable Reading** is refused too. An IP
restriction is optional. Both key types are accepted: HMAC ("system generated") and Ed25519
("self-generated"). Note that Binance documents Ed25519 keys for `api.binance.com` only. If
a futures, options or Portfolio Margin host refuses the key after `api.binance.com` accepted
it, the connection is not rejected: that host is not read (it is asked again a week later, or
at once when you update the key), and a warning names the host (for an Ed25519 key, it asks
for an HMAC key to include it). Its wallets' earlier balances keep counting until it is read
again, except Portfolio Margin's: while Portfolio Margin is on, the Cross Margin and futures
wallets it holds count nothing, so if `papi.binance.com` refuses the key (as it may an Ed25519
key), Portfolio Margin's assets are not counted at all. A key `api.binance.com` refuses is
rejected.

### 2. Add the connection

In Accounts → Add account choose **Binance** and enter a display name, the key type, the API
key and its secret (for an Ed25519 key, the private key in PEM format and, if it has one, its
passphrase). The key is stored encrypted and is never shown again; **Update key** replaces it.
A Binance account can be connected once. Binance reports no expiry for a reading-only key, so
there is no expiry reminder; a rejected key shows as needing a new one and notifies you.

### What the first sync does

The first sync walks every history endpoint back as far as Binance serves it, then asks for
the trades of every symbol Binance lists, since the trades endpoint needs a symbol. That is
about 3,750 requests, roughly 15 minutes at Binance's `/api` rate limit; Lararium paces
itself under the limit. The first sync is resumable: if it is interrupted, the next one
continues where it stopped. Later syncs run every 4 hours, and **Sync now** always runs.
They ask from 7 days before the last one, so a deposit that confirms later is picked up.

Binance does not list everything that moved a balance (a P2P purchase made long ago, for
example). Per asset, the difference between the earliest balance Binance reported and what
the records add up to is posted once as an **Opening balance adjustment**, dated the day
before the account's earliest record. It is derived afresh on every sync, so a late record
from before that balance moves it.

### Reconciliation differences

Every sync compares, for each account and asset, the change between two balance reports with
the sum of the records between them. If they disagree, the connection lists a **reconciliation
difference** and sends one notification. The balance stays what Binance reports; the
difference stays listed until a record explains it, and nothing is corrected automatically.
Notifications never carry values, addresses or hashes.

### What is reported instead of handled

Lararium names, once, what it cannot handle. Each one is listed in the connection's warnings,
and all the new ones of a sync come in one notification, on one line. Each names a field, a
record type, a wallet, a symbol or an asset, never a value:

- a permission of the key Lararium does not know (the key is also refused when it is on), a
  wallet, field, record type, status or value Binance's documentation does not list;
- Portfolio Margin being on: its balance is counted, its records are not posted;
- Trading Bots or Copy Trading holding something: Binance lists no records for them, so each
  change of theirs shows as a reconciliation difference;
- a symbol you traded that Binance no longer lists: its trades cannot be fetched, so trades of
  it that were not fetched before show as reconciliation differences;
- an asset no source can price, and a fiat currency Lararium has no instrument for (it is not
  counted).

### Withdrawals to your own wallet

An on-chain withdrawal to an address Lararium doesn't know goes to Unassigned, and the address
appears in Suggestions. To make it a transfer, open an account's **Identifiers** on the
Accounts page and add the wallet's address as a **Chain address**, as in
[Registering identifiers](#registering-identifiers). Withdrawals to it then show as transfers
in transit, with the network fee posted separately. Each deposit and withdrawal also stores
its transaction hash, network and addresses, so wallets can be paired by hash later.

### Fiat deposits from your bank

A fiat deposit or withdrawal by bank is a transfer between your bank account and "Binance Spot"
once your bank's row names the account Binance's fiat channel pays into or from. Register that
bank account, as your bank shows it, on the "Binance Spot" account (its **Identifiers**, as in
[Registering identifiers](#registering-identifiers)), as you would for IBKR. A card purchase
pairs with your card payment once Binance is registered as a **card merchant** of "Binance
Spot". A P2P order's bank payment goes to someone else's account, so it never pairs by itself:
pair the two by hand if you want them shown as one transfer. Unpaired, the bank's row and
Binance's cancel out on Unassigned, so net worth is right either way.

### Prices

Binance holdings are valued in EUR from a daily price for each asset:

- **Binance's daily bars**, converted to EUR through Binance's own EUR market (the asset's EUR
  pair, or its USDT pair divided by `EURUSDT`). Stablecoins are priced the same way, never
  assumed to be worth one.
- **CoinGecko**, optional. Set `LARARIUM_COINGECKO_API_KEY` in `infra/.env` (a Demo-plan key
  works) and run `make up`. For any asset Binance does not price up to yesterday (one with no
  market on Binance, or whose pair stopped trading), it fills the days of the last 365 that
  have no Binance price; it is never used on a day Binance has a price. With the key,
  CoinGecko's listing of Binance's markets also gives each Binance asset its CoinGecko id,
  which decides which existing instrument the asset is (the same coin held elsewhere).
  Without the key an asset Binance cannot price shows as missing a price.
  CoinGecko's terms require attribution: Price data provided by
  [CoinGecko](https://www.coingecko.com).
- **ECB reference rates**, fetched daily through Frankfurter (`api.frankfurter.dev`, no key)
  on every installation, with or without a Binance connection, so EUR prices can be shown in
  your reporting currency. They only fill days for which no other source has a rate between
  those two currencies.

## Connecting a Bitcoin wallet

A Bitcoin wallet is a connector: the `worker` syncs it every 6 hours (and on **Sync now**) from
an Esplora server, which only answers public chain queries. It only reads: it sends only GET
requests, only to that one server, and it never holds a key that can spend. One connection is one
wallet and one account, whose balance is its transactions, checked against the balance the chain
reports.

On Accounts → Add account, pick **Bitcoin wallet** and enter the wallet in one of three forms:

- **An Electrum master public key**: Electrum's Wallet → Information shows it. Pick the wallet
  type (single key, multisig, 2FA or old seed) and paste the key or keys.
- **An output descriptor** from Bitcoin Core, Sparrow or another wallet: one with a `<0;1>` step,
  or a receiving and a change descriptor. Legacy, nested and native SegWit, Taproot (key path)
  and multisig descriptors work.
- **A list of addresses**: Electrum's "imported addresses" wallet, or any address you want
  watched. Nothing is derived; the list is the wallet.

Before saving, the form shows the first receiving address it derived: compare it with Electrum's
Addresses tab, and a wrong wallet type shows up as a different address. Lararium refuses private
material (an extended private key, a WIF key, a seed phrase) and keys of other networks, never
stores or echoes it, and encrypts the key or descriptor you give at rest, because a public key
reveals every address of the wallet. Never enter a seed phrase anywhere.

Gap limits (how many unused addresses in a row Lararium scans past) default to 20 and 10 for an
Electrum key and 20 and 20 for a descriptor; change them on the connection card under Advanced.

Notes:

- **Server.** Chain data comes from the Esplora server in `LARARIUM_ESPLORA_URL` (in `infra/.env`;
  the default is `https://mempool.space/api`). A self-hosted Esplora server keeps your addresses
  from a public one. The client sends at most one request a second.
- **Confirmed only.** A transaction is posted once it has a confirmation; an unconfirmed one is
  shown on the connection card. One that leaves the chain is voided again.
- **Prices.** BTC is valued from Binance's public daily bars, the same price as BTC held at
  Binance, with no key needed. Before January 2020 there is no price and the days show as missing
  a price.
- **Transfers.** Each address of the wallet is registered to its account, so a Binance withdrawal
  to it is a transfer in transit, paired with the wallet's receipt by transaction hash; the
  network fee stays a separate fee transaction.
- **Checks.** A difference between the posted balance and the chain's is a warning on the
  connection, never corrected automatically.

## Webhooks through Cloudflare Tunnel

Polling every 30 minutes works without this. To see payments within about a minute, Monzo
needs a public URL to call. Only a tiny receiver is exposed, through a Cloudflare Tunnel, so no
port on your server is opened:

1. In Cloudflare Zero Trust create a tunnel and copy its token into `CLOUDFLARE_TUNNEL_TOKEN`.
   Add a public hostname (for example `hooks.example.com`) with the service
   `http://webhook-in:8000`, and set `LARARIUM_WEBHOOK_BASE_URL` to `https://hooks.example.com`.
2. Generate the path secret into `LARARIUM_WEBHOOK_SECRET`: at least 32 characters, using only
   letters, digits and `. _ ~ -` (hex from `openssl rand -hex 32` is simplest). The receiver
   refuses anything else. Monzo's deliveries are unsigned, so this secret in the URL is what
   tells yours from anyone else's.
3. In the zone's WAF add a custom rule with the action Block and this expression, so that
   nothing but Monzo's `POST /monzo/...` reaches the tunnel:

   ```
   not (http.request.method eq "POST" and starts_with(http.request.uri.path, "/monzo/"))
   ```

4. Set `COMPOSE_PROFILES=webhook` in `infra/.env`, then run `make up`. The profile makes the
   receiver and the tunnel part of the stack, so `make up` builds and starts them with
   everything else (the `worker` and `api` need the three variables too). To turn webhooks
   off, clear the three variables and `COMPOSE_PROFILES`, then run `make down` and `make up`:
   `make up` alone leaves the receiver and the tunnel running.

   Syncs then register `https://hooks.example.com/monzo/<secret>` with Monzo. The receiver
   stores each delivery and answers at once; the worker turns it into a sync within a minute.
   A wrong secret gets 404, like any other path.

The receiver runs uvicorn without an access log (the secret is in the URL path); keep it that
way, and don't put the secret in your Cloudflare logs or dashboards.

**Existing databases.** `infra/postgres/roles.sql` only runs on a fresh volume, so a database
created before the webhook receiver has no `lararium_webhook_in` role, and migration 0011 skipped
its grants. Once, before setting `COMPOSE_PROFILES=webhook`: set `LARARIUM_WEBHOOK_IN_PASSWORD`
in `infra/.env`, run `make up` (this recreates `db` with the variable; the data stays), then:

```bash
docker compose -f infra/compose.yaml --env-file infra/.env exec -T db \
  psql -v ON_ERROR_STOP=1 -U postgres -d lararium <<'SQL'
\getenv webhook_in_pw LARARIUM_WEBHOOK_IN_PASSWORD
CREATE ROLE lararium_webhook_in LOGIN PASSWORD :'webhook_in_pw';
GRANT USAGE ON SCHEMA core TO lararium_webhook_in;
GRANT INSERT ON core.webhook_inbox TO lararium_webhook_in;
SQL
```

## Feishu notifications

Lararium can message you when a connection needs re-authorising or a sync keeps failing. In
a Feishu group add a custom bot, turn on signature verification, and copy the webhook URL and
the signing secret into `LARARIUM_FEISHU_WEBHOOK_URL` and `LARARIUM_FEISHU_SECRET` (both in
`infra/.env`; `make up` passes them to the worker and the api). With neither set there are no notifications.
Messages never contain credentials.

## Importing statements

For accounts no connector syncs, upload the statement files your bank exports. Nothing reaches
the ledger until you have reviewed it.

1. **Upload.** For a bank in the catalog (below), go to Accounts → Add account and pick the
   bank: upload the file, and Lararium recognises which of the bank's formats it is and makes
   or reuses the profile for it. For any other file, use Data → Statement files and choose a
   profile (how to read this bank's file; see below). Either way, choose the account (or name
   a new one) and optionally a currency for files that don't state one. Files are at most
   5 MiB and 20,000 rows. The file is kept as a document (in the `documents` volume) and never
   deleted. An account added before account types existed can be given its type with
   `PATCH /api/v1/finance/accounts/{id}` and the body `{"type_key": "<key>"}`; the statement
   keys are `hsbc_uk`, `lloyds`, `boc_uk`, `revolut.current`, `revolut.savings`, `tembo`,
   `lemfi` and `trading212.cash_isa`. The account must be a manual transactions account whose
   shape matches the type; once typed, its card on Accounts shows **Upload file**.
2. **Review.** The batch page lists every row as **new**, **duplicate** (already in the
   ledger), **skipped** (a zero amount, or left out by the profile's `include_only`; the reason
   is shown) or **error** (couldn't be read, or breaks the running balance). Any error blocks
   the commit: fix the profile or the file, discard the batch and upload again. Warnings above
   the rows say when the file has no balances, or when committing it would change another
   import's opening adjustment.
3. **Commit.** Each new row becomes a transaction; duplicates and skipped rows never do.
   Discard instead to drop a staged batch.
4. **Roll back.** Rolling back a committed batch voids its transactions (nothing is deleted),
   so the same file can be imported again. A batch whose rows another committed batch skipped
   as already imported can't be rolled back until that other batch is: the error names it.

**Which accounts take imports.** Only open, manual accounts (not synced from a connection) whose
balance mode is `transactions` or `hybrid`. A `snapshots` account's balance ignores
transactions, so imports into it are refused rather than silently not counting.

**The other side of each row.** A bank row has one side; the ledger is double-entry. The other
leg goes to the **Unassigned** system account, the same one Monzo uses, which never changes net
worth. A statement rarely starts on the account's first day, so on a `transactions` account the
import also adds an **opening adjustment** (against **Opening balances**) the day before the
statement's first row, so the balance after it matches what the statement says. When a
statement for an earlier period arrives later, the adjustments of every import into that account
are re-aligned at commit and at rollback, so an opening balance is never counted twice; the
review page warns you first. A later import that needs an adjustment usually means a statement
period is missing: discard it and import the gap first. Hybrid accounts take no adjustment,
because their snapshots anchor the balance.

**Everything the file says is stored.** Each row keeps its date and value date, the time of day
when the file gives one and what it gives it to (`time_unit`: `day` when the file gives only a
date, so the row sits at that day's midnight, else `minute` or `second`), payee and memo,
cheque number, the bank's type code, counterparty name, sort code, account number and payment
reference, and further fields where a statement prints them (payment kind, bank reference,
purpose code, remittance text, counterparty bank, the last digits of a masked counterparty
account; for Revolut, when a payment was started, the card it was made with, and for a payment
in another currency its amount there and the bank's and the ECB's rates), each in its own
column, plus the whole source row. Each statement keeps its period,
opening and closing balance, money in and out, interest paid when it totals that apart, payment
counts, reference number and date, the account as printed (type, name, sort code, account
number, IBAN, BIC, customer number, branch, the bank holding it), the arranged overdraft limit
and its interest rates (with the days a rate applies on and how often it pays, when printed). The account a file names must agree with the earlier imports into the same ledger
account, or the upload is refused (the message shows only the last four digits).

**Imports and transfers.** Committing a statement registers the sort code and account number it
names to the account (as on Registering identifiers), and passes its rows through transfer
matching: a row that is the other side of a transfer from a connected account replaces the
transfer's placeholder instead of counting twice, and the Transfers page treats it like any
other record. A row naming the other account is matched through the registry. A row naming no
account, and not of a card type, is taken by amount and date unless the transfer's window starts
before the first day the account's imports list in full (an export may cut its last day
short, and one whose rows carry a `started_at`, as Revolut's CSV does, or an OFX file whose
`DTSTART` gives a time of day other than midnight, its first day too):
before it, the real row may be inside the account's opening, never to be imported, and an
unrelated payment of the same amount must not stand in for it. An account's opening date (asked
for when an upload creates the account) lets matching count the days before its first upload as
empty: an upload listing in full from on or before that date lists all time before it too. When
the record naming the account
is a payment, its window starts the day before it, since a statement giving only dates can date
a payment after the money left. A row whose file gives its time to the second, received no
earlier than two minutes before a payment that is a connected account's record, is checked
from the payment's own day instead, in the time zone the row's file is read in (its profile's,
UTC for a Trading 212 Cash ISA; else yours), which the row is booked in: a receipt does not come
before its payment. (An OFX row is booked on the date its own time is written in, which may not be
that zone; this check can then still start a day late after a payment made just after midnight in
summer.) An imported payment never counts, even one timed to the second: its time may be when
the bank posted it (as an OFX file's is), after the money left. The window itself, and so the
candidates, stay as they are. A row the check refuses is still a candidate, just not one taken
by itself: its transfer needs attention (*Not listed in full*, or *Several candidates* when there
are others), and so does any other whose candidate it is too.
After the last day imported a row is taken: should it not be the real one, the next statement
brings the real row, and the transfer goes to Needs attention with both as candidates. On a
Transactions account, a transfer whose window lies wholly on
days its statements list or open with is settled instead (*before history*), so the account
stays at its statements' balances. That includes a receipt booked too late to pair: it stays on
Unassigned, and the transfer shows under Recent rather than as needing attention. Leave no
statement out between imports: a transfer in a missing month is paired only once you import it.
Rolling back a batch unlinks its rows first, so the placeholders come back, and takes off the
account's registration of that bank account, unless another import into the account still
names it (the next import naming it registers it again).

### Formats

Under Import profiles, **Add from catalog** creates a ready profile for each bank format below;
for each bank use the recommended one, which carries the most information.

| Bank | Format | Recommended |
|---|---|---|
| HSBC UK | PDF statement | yes |
| HSBC UK | midata CSV, OFX, CSV (transaction list, no header row), QIF | |
| Lloyds | CSV | yes |
| Lloyds | PDF statement, QIF | |
| BOC UK | PDF statement | yes (the only format) |
| Tembo | PDF statement | yes (the only format) |
| LemFi | PDF statement (GBP account and savings) | yes |
| LemFi | CSV (GBP account and savings) | |
| Revolut Current | PDF statement | yes |
| Revolut Current | CSV | |
| Revolut Savings | PDF statement | yes |
| Revolut Savings | CSV | |

LemFi's PDF carries everything its CSV does (the same rows, with each row's time and its
payment details) and more: the statement period, opening and closing balance, money in and out,
the savings account's interest, the account's IBAN, sort code and bank, and the savings rate.
A file of a period without transactions (LemFi exports one for an empty month) is refused as
empty: there is nothing to import.

Revolut's two accounts export differently, so each has its own entries. The current account's
CSV has only the payment's type, its start and completion times and its fee over the PDF; the
PDF adds the account (sort code, account number, IBAN, BIC), the balance summary, and each
payment's reference, other side, card and, for another currency, its amount there and the rates.
The savings PDF has the CSV's rows plus the account, the product and a total for each kind of row.

A PDF statement is read by a layout written for that bank, which checks itself: the summary
(opening and closing balance, money in and out, payment counts) must equal the rows, every
printed balance must follow from the amounts, every row must have exactly one amount, a date
inside the statement period and a type code (where the bank prints them; LemFi doesn't), and
every word in the table must belong to a row. Revolut's current account prints no type codes:
its card payments are told by their card. Its pending and reverted payments, which the summary
leaves out, are kept as skipped rows. Only one currency of a Revolut statement may show any
money; a statement with two is refused. A statement made on or before the last day of its
period (Revolut's, when the period runs to the day you download it) lists that day only in
part, as an export does, and its closing balance, taken when it was made, is kept with no date;
end a Revolut statement on a day that is over to have it all. Tembo prints no opening balance
and no totals: there its Plan value must equal the rows' last balance, its transaction type
gives each amount's direction, and its page numbers and period (first to last row) must leave
nothing out. A Tembo statement lists everything from the account's opening to the day it is made, so it
lists in full every day from its Account open date to the day before its Valuation date. LemFi's money in and out totals may each be a penny below their
rows' sum (LemFi cuts them down to the penny); interest and the closing balance must still
follow from the rows exactly. A LemFi statement must also number all its pages ("Page n of
N"), so one missing a page is refused.
A statement that doesn't add up is refused as a whole, naming the failed check, rather than
imported with wrong numbers. You can import different formats of the same account over
overlapping days, for example PDF statements for the past and the OFX export for the weeks
since, in either order: rows on days an earlier import already covers are matched against it.

### Profiles

A profile is JSON, checked by the server when you save it. `format` is `csv`, `ofx`, `qif` or
`pdf`; every format takes an optional `timezone` (an IANA name such as `Europe/London`; the
default is Lararium's time zone), which turns dates into times without moving the date written
in the file, and `card_types`: the bank's type codes for card payments, cash withdrawals and
cheques (the catalog sets them, e.g. HSBC's `VIS` and `)))`, Lloyds' `DEB`; OFX defaults to
`POS`, `ATM` and `CHECK`). A row of such a type is never taken as the other side of a transfer
by amount and date (below).

- **`csv`**: `columns` (below), `date_format` (a `strptime` format such as `%d/%m/%Y`; one with
  a time such as `%d %b, %Y %H:%M` keeps the time of day), `encoding` (`utf-8-sig`, the default,
  `utf-8`, `cp1252` or `latin-1`), `delimiter` (`,`), `skip_rows` (lines before the header,
  0–50), `header` (the column names in order, for a file without a header row),
  `skip_footer_rows` (0–20) and `overdraft_footer_label` (the first cell of the footer line
  with the arranged overdraft limit), `include_only` (`{"column": ["value", ...]}`: rows with
  another value are skipped, e.g. pending card payments), `row_order` (`oldest_first` or
  `newest_first`), `sign` (below), `amount_format` (`decimal_separator`, `.` or `,`;
  `thousands_separator`, none by default, or `,` `.` space `'`), `currency` (every row's
  currency, for a file that states it once rather than per row, such as LemFi's `Money in
  (GBP)`; otherwise the one picked at upload, or a mapped `currency` column) and
  `interest_descriptions` (the descriptions of rows that pay interest, for a bank that prints
  no type codes, such as LemFi's `Savings Interest Payout`: like a card payment, such a row
  is never taken as the other side of a transfer by amount and date), and
  `period_from_filename` (a regular expression searched in the uploaded file's name, with named
  groups `start` and `end`, each a `YYYY-MM-DD` date, for a bank that names its export by its
  period, such as Trading 212's Cash ISA: a match is the file's period, every day of it listed in
  full but the last; a name that gives none, or a range a row falls outside, leaves the upload
  as read, with a warning), and `family_notes` (`{"column": "Notes", "types": ["Deposit",
  "Withdrawal"], "within": [...], "outside": [...]}`, which needs `columns.type`: for a
  provider whose notes say whether a row moved money between your own accounts of one family,
  as Trading 212's do. For a row of one of the `types`, a cell matching a `within` pattern in
  full, such as the empty pattern for an empty cell, is a move within the account's family, one
  matching an `outside` pattern is a movement outside it, and any other cell is a row error that
  names the column, never the value; the account must be of a type with a family). A line that
  repeats the header is not a row.
- **`columns`** names the file's columns: `date`, `description` (a list; several are joined
  with a space), then either `amount` or both `inflow` and `outflow`, and optionally `balance`,
  `currency`, `external_id`, `fee` (charged on top of the amount), `type`, `value_date`,
  `payee`, `memo`, `check_number`, `counterparty_name`, `counterparty_sort_code`,
  `counterparty_account_number`, `reference` (the payment reference), `started_at` (when the
  payment was started, in `date_format`, which must then have a time; `date` is when it
  completed; an export read with it lists its first day only in part, since its rows may be
  picked by when they started), and the statement's own `account_sort_code`, `account_number`
  and `account_type` (its product, e.g. Revolut's `Product`; every row must give the same).
- **`extract`** reads typed fields out of a column that holds several:
  `[{"column": "Details", "patterns": ["<regex>", ...]}]`. The first pattern that matches a
  non-empty cell in full fills the fields its named groups name (`payee`, `memo`,
  `check_number`, `counterparty_name`, `counterparty_sort_code`, `counterparty_account_number`,
  `counterparty_account_ending`, `counterparty_bank`, `reference`); a cell no pattern matches
  makes the row an error. A field comes from one place: a mapped column or one extract.
- **`ofx`**: `sign`.
- **`qif`**: `date_format`, `encoding`, `amount_format` (`,` thousands by default) and `sign`.
- **`pdf`**: `layout`: `hsbc_uk_statement`, `lloyds_statement`, `boc_uk_statement`,
  `revolut_current_statement`, `revolut_savings_statement`, `tembo_statement` or
  `lemfi_statement`.

**Signs.** Profiles speak of **inflow** (the account's balance goes up) and **outflow**. With
one `amount` column, `sign` says which way it points: `inflow_positive` (the default) or
`outflow_positive`; with `inflow` and `outflow` columns the amount is inflow minus outflow. On
a credit card (a liability) a purchase is an outflow, making the balance more negative, and a
payment to the card is an inflow, bringing it back towards zero. So a card export that lists
purchases as positive numbers needs `"sign": "outflow_positive"`.

**Duplicates.** A row is a duplicate when a committed row of the same account has the same key:
its external ID (an OFX `FITID`, or a mapped `external_id` column) when it has one; otherwise its
date, amount, currency, description and running balance (with the time of day, when the file
gives one, only for rows whose other fields are all alike: money in and back out twice a day can
leave the same balance); otherwise those without the balance. Either of the last two also counts
how many identical rows come before it in the same file, so two real identical purchases on one
day are both imported, and both are duplicates when the file comes again; rows with a balance
are counted so only in a file without times of day (with times, rows alike to their time are an
error). The running balance can repeat when it comes back to the same figure on the same day
(the same transfer in twice, with a payment between). The count matches across files because a
bank's file never starts partway through a day, though it can end partway through one (an
export taken during the day): each file lists a day's rows from its first, so the nth such row
is the same row in every file. Files in different
formats don't share keys, so on days an earlier import already covers, rows are matched to that
import's rows by date and amount instead: the matched ones are duplicates and any other is an
error. A file that lacks a row the earlier import has on those days is refused at upload; if
the new file is right, roll the earlier import back first.

**Example files.** `backend/src/lararium/modules/finance/importing/examples/` holds synthetic
Example Bank files (`example-bank.csv`, `.ofx`, `.qif`) and the profiles for the first two
(`example-bank-csv.json`, `example-bank-ofx.json`). Paste a profile's JSON into a new profile,
pick GBP at upload, and import into a manual `transactions` account to try the flow.

### Known limits

- A profile is read as it is when the file is staged. If you pick a profile for an upload
  and the profile is edited in another tab before you press Upload, the file is read with the
  edited profile. The batch page shows every row's amount before anything is committed, so a
  file read with the wrong signs is caught there: discard it and upload again.

### Verifying against your real statements

The tests use synthetic files. To check that your own statements still import correctly, for
example after changing the import code, put each bank's files in a folder of its own, named
starting `HSBC`, `Lloy` (Lloyds), `BOC`, `Revolut`, `Tembo` or `LemF` (LemFi), one account
per folder (LemFi's GBP and savings accounts each get one; for Revolut, say `Revolut current`
and `Revolut savings`: the files tell which account a folder holds), all under one directory,
and run:

```bash
make real-check REAL_ROOT="$HOME/Downloads"
```

It imports every file into the same throwaway PostgreSQL container `make check` uses, twice:
statements first, then exports first. Each time, every file must commit with no error row, and
every statement's closing balance must hold on its own date. Rolling everything back, newest
first, must be allowed and leave a zero balance. It prints only counts and pass or fail: error
text has its digits and file names masked. The stored copies go to a temporary directory that
is removed at the end, and the container is removed with it. Wherever Docker runs (a remote
Docker host, say), the files' contents are sent there for the run. `make check` and CI skip it.

To check an eToro account statement the same way, pass it as `ETORO_STATEMENT`, alone or with
`REAL_ROOT` (at least one of the two is needed):

```bash
make real-check ETORO_STATEMENT="$HOME/Downloads/statement.xlsx"
```

It reads the statement, which must parse with nothing flagged, and checks its own running
balance: per second, the balance after the second's rows must be the balance before plus the
cash they move. It then uploads it to a throwaway eToro connection in the same container (with
a stand-in for the first sync, so no eToro key is used): nothing may be refused or flagged,
every row must be stored and typed, and every transaction must balance. Open positions the
statement never closes wait for the API's data there, and are counted, not failed. It prints
how many rows of each sheet it read and how many records it produced, and pass or fail: no
value, id, name or date from the file.

## Secrets: encrypting `infra/.env` with SOPS + age

`infra/.env` holds every credential and is ignored by git. To keep an encrypted copy
(for example next to your backups), use [SOPS](https://github.com/getsops/sops) with
[age](https://github.com/FiloSottile/age):

```bash
# Once: create a key pair. Keep keys.txt safe and separate from the encrypted file.
mkdir -p ~/.config/sops/age
age-keygen -o ~/.config/sops/age/keys.txt   # prints the public key: age1...

# Encrypt
sops encrypt --age age1... --input-type dotenv --output-type dotenv \
  infra/.env > infra/.env.sops

# Decrypt (e.g. on a new server)
SOPS_AGE_KEY_FILE=~/.config/sops/age/keys.txt \
  sops decrypt --input-type dotenv --output-type dotenv infra/.env.sops > infra/.env
chmod 600 infra/.env
```

`infra/.env.sops` is ignored by git too; don't force-add it to a public repository.

## Backup and restore

```bash
make backup   # or: infra/backup/backup.sh
```

This writes `$BACKUP_DIR/lararium-<UTC timestamp>.dump` (`pg_dump` custom format; a relative
`BACKUP_DIR` is relative to the repository root) and, with the same timestamp,
`documents-<UTC timestamp>.tar`: the statement files (uploaded, or fetched from IBKR) from the
`lararium_documents` volume, read through the `api` container. The stack must be running:
without the `api` container the backup fails rather than leave a dump without its documents. If
`RESTIC_REPOSITORY` is set in `infra/.env`, it then runs `restic backup "$BACKUP_DIR"`, using
`RESTIC_PASSWORD`; the `restic` binary must be installed on the host. To run it nightly, add a
cron entry such as `0 3 * * * cd /path/to/lararium && make backup`.

Restore a dump into a new database (the script refuses to overwrite an existing one):

```bash
infra/backup/restore.sh backups/lararium-20260101T030000Z.dump lararium_restore
docker compose -f infra/compose.yaml --env-file infra/.env exec -T db \
  psql -U postgres -d lararium_restore -tAc "select count(*) from finance.instruments"
```

To make the restored copy live, stop everything that connects to the database (all services
but `db`, in every profile, so a receiver started under one since turned off stops too), swap the database names, and start the stack again. PostgreSQL won't rename a
database while anyone is connected to it.

```bash
docker compose -f infra/compose.yaml --env-file infra/.env --profile '*' stop
docker compose -f infra/compose.yaml --env-file infra/.env start db
docker compose -f infra/compose.yaml --env-file infra/.env exec -T db psql -U postgres \
  -c "ALTER DATABASE lararium RENAME TO lararium_old" \
  -c "ALTER DATABASE lararium_restore RENAME TO lararium"
make up
```

Restore the documents into the `lararium_documents` volume (the dump's rows refer to them by
hash; files already there are overwritten with identical copies):

```bash
docker run --rm -v lararium_documents:/d -i alpine tar -C /d -xf - < backups/documents-20260101T030000Z.tar
```

On a fresh server, first set `LARARIUM_MASTER_KEY` in `infra/.env` to the key of the server
the dump came from (from your separate key backup, or `infra/.env.sops`), not a new one: the
stored credentials in the dump were encrypted with it, and under any other key every
connection would have to be added again. Then run `make up` (it creates the roles and an
empty, migrated database), and restore and swap as above.

### Restore rehearsal

Rehearse a restore now and then, on a Docker host that is not the production one (from any
machine with the repository and access to that host through a docker context):

```bash
make restore-rehearsal CONTEXT=<docker context> \
  DUMP=backups/lararium-20260101T030000Z.dump DOCUMENTS=backups/documents-20260101T030000Z.tar
```

`infra/backup/rehearse-restore.sh` starts a throwaway PostgreSQL 18 there with the same roles
as the stack, then follows the steps above and checks each one:

1. `restore.sh` restores the dump into a new database, and the names are swapped;
2. every table holds as many rows as the dump has for it, counted from the dump itself;
3. the documents tar is unpacked into a throwaway volume, and every document the database
   refers to is there, readable by the api (same image, user and path), with the content its
   hash names;
4. `alembic upgrade head` runs as the stack's `migrate` service would (an older backup is
   upgraded), then `python -m lararium.restore_check` checks the revision is the code's head,
   every transaction balances and the transfer invariant holds.

It prints table names, row counts, document hashes and transaction ids, never amounts or
descriptions, and exits non-zero if any check fails. The database gets no published port: it
sits on an internal Docker network that only the check container joins. The backend image is
built on that host from your working tree. The container, volume and network are removed when
the run ends, however it ends; the `postgres:18`, `alpine` and `lararium-rehearsal` images stay
cached. The backup is real data on that host while the run lasts, so use a host you trust with it.

## Dependency licences

`make check` runs `make license-check`: every production dependency (the backend's `uv.lock`
without the dev group, which is what the image installs, and the web app's dependencies without
devDependencies) must declare an SPDX licence compatible with AGPL-3.0-or-later. The allowed
licences, and the reviewed exceptions for packages whose metadata isn't a clear SPDX
expression, are in [`tools/licenses.toml`](tools/licenses.toml). An unknown or incompatible
licence fails the check. To accept one, review the package's licence files and add an
`[[exception]]` with the declared string exactly as the check prints it, what you concluded, and
why. An exception that no longer matches (the package left, or its declared licence changed)
fails the check too.

## License

[AGPL-3.0-or-later](LICENSE).
