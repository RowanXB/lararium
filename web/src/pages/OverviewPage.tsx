import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { ArrowDownRight, ArrowUpRight, Plus } from "lucide-react";
import { Fragment, type ReactNode, useCallback, useMemo, useState } from "react";

import {
  type CashFlowOut,
  getCashFlow,
  getHoldings,
  getNetWorth,
  type HoldingOut,
  listAccounts,
  listTransfers,
} from "../api";
import { CashFlowChart } from "../components/charts/CashFlowChart";
import { NetWorthChart } from "../components/charts/NetWorthChart";
import { type Share, ShareChart } from "../components/charts/ShareChart";
import { CurrencyPicker } from "../components/CurrencyPicker";
import { initialChoice, RangePicker, rangeSearch } from "../components/RangePicker";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../components/ui/table";
import { categoryLabel } from "../lib/category";
import { financeSettingsQuery, useReportCurrency } from "../lib/currency";
import { dayBefore } from "../lib/dates";
import { errorMessage } from "../lib/errors";
import {
  formatMoney,
  formatQuantity,
  isZeroDecimal,
  negateDecimalString,
  subtractDecimalStrings,
  sumDecimalStrings,
} from "../lib/format";
import { bucketFor, dayLabel } from "../lib/range";
import { CHART } from "../lib/theme";
import { needsAttention } from "./TransfersPage";

// Instruments allow up to 30 decimals; Intl drops the trailing zeros.
const MAX_DECIMALS = 30;

const STATUS_LABELS: Record<HoldingOut["status"], string> = {
  ok: "OK",
  missing_price: "Missing price",
  missing_fx: "Missing FX rate",
};

function missingMessage(count: number): string {
  return count === 1
    ? "1 item is missing a price or FX rate and is excluded from net worth"
    : `${count} items are missing a price or FX rate and are excluded from net worth`;
}

// The latest day has its own message above; this covers the rest of the chart's range.
function earlierIncompleteMessage(days: number): string {
  return days === 1
    ? "1 earlier day in the chart leaves out items missing a price or FX rate (marked in amber)"
    : `${days} earlier days in the chart leave out items missing a price or FX rate (marked in amber)`;
}

// The close the change is counted from is the day before the chart's first.
const OPENED_INCOMPLETE =
  "The close before the range, which the change is counted from, leaves out items missing a price or FX rate";

// Payments without an FX rate, and holdings whose gain has no price or rate.
function missingFlowMessage(count: number): string {
  return count === 1
    ? "1 entry is left out of income and spending for lack of a price or an FX rate"
    : `${count} entries are left out of income and spending for lack of a price or an FX rate`;
}

// What else moved net worth over the range besides income and spending (design §4.6), each
// signed as it moved it: money leaving that the source marks not spending took it down.
function reconciliationParts(flow: CashFlowOut): { label: string; amount: string }[] {
  const r = flow.reconciliation;
  return [
    { label: "Moved in kind", amount: r.moved_in_kind },
    { label: "Coins spent on fees", amount: r.non_trade_coin_fees },
    { label: "Unexplained", amount: r.unexplained },
    { label: "Not counted as spending", amount: negateDecimalString(r.not_spending) },
  ].filter((part) => !isZeroDecimal(part.amount));
}

function groupByAccount(holdings: HoldingOut[]): HoldingOut[][] {
  const groups = new Map<string, HoldingOut[]>();
  for (const holding of holdings) {
    const group = groups.get(holding.account_id);
    if (group) group.push(holding);
    else groups.set(holding.account_id, [holding]);
  }
  return [...groups.values()];
}

// A share of a whole as a percentage, for a bar's width or a label: an approximation, so a
// float is fine here; the amounts beside it stay exact strings.
function percent(part: string, whole: string): number {
  const total = Number(whole);
  return total > 0 ? (Number(part) / total) * 100 : 0;
}

function Notice({ children }: { children: ReactNode }) {
  return (
    <div
      role="status"
      className="space-y-1 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-warning"
    >
      {children}
    </div>
  );
}

function Figure({ label, value, tone, note }: { label: string; value: string; tone?: string; note?: string }) {
  return (
    <Card>
      <CardContent className="space-y-1">
        <p className="text-sm text-muted-foreground">{label}</p>
        <p className={`text-2xl font-semibold tabular-nums ${tone ?? ""}`}>{value}</p>
        {note && <p className="text-sm text-muted-foreground">{note}</p>}
      </CardContent>
    </Card>
  );
}

// A row with a bar behind its name: how much of the whole it is.
function BarRow({ name, amount, share, color }: { name: string; amount: string; share: number; color: string }) {
  return (
    <li className="space-y-1.5">
      <div className="flex items-baseline justify-between gap-3 text-sm">
        <span className="truncate">{name}</span>
        <span className="shrink-0 tabular-nums">{amount}</span>
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-muted">
        <div
          className="h-full rounded-full"
          style={{ width: `${Math.max(0, Math.min(100, share))}%`, backgroundColor: color }}
        />
      </div>
    </li>
  );
}

function Welcome() {
  return (
    <div className="mx-auto max-w-xl space-y-6 py-16 text-center">
      <div className="space-y-2">
        <h1 className="text-3xl font-semibold tracking-tight">See all your money in one place</h1>
        <p className="text-muted-foreground">
          Connect a bank or broker, upload a statement, or type in a balance.
        </p>
      </div>
      <Link
        to="/accounts/new"
        className="inline-flex h-10 items-center gap-2 rounded-lg bg-primary px-5 font-medium text-primary-foreground hover:bg-primary/85"
      >
        <Plus className="size-4" aria-hidden />
        Add your first account
      </Link>
    </div>
  );
}

function HiddenAccounts({ flow, currency }: { flow: CashFlowOut; currency: string }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>Moved to and from hidden accounts</CardTitle>
        <CardDescription>
          A hidden account counts as someone else's, so this is in income and spending above
        </CardDescription>
      </CardHeader>
      <CardContent>
        <ul className="divide-y">
          {flow.hidden_accounts.map((account) => (
            <li
              key={account.account_id}
              className="flex flex-wrap items-baseline justify-between gap-3 py-2 text-sm first:pt-0 last:pb-0"
            >
              <span className="font-medium">{account.name}</span>
              <span className="flex gap-4 tabular-nums">
                {!isZeroDecimal(account.moved_out) && (
                  <span className="text-spending">
                    Moved in {formatMoney(account.moved_out, currency)}
                  </span>
                )}
                {!isZeroDecimal(account.moved_in) && (
                  <span className="text-income">
                    Taken out {formatMoney(account.moved_in, currency)}
                  </span>
                )}
              </span>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}

function SpendingByCategory({ flow, currency }: { flow: CashFlowOut; currency: string }) {
  const shares: Share[] = useMemo(
    () =>
      flow.categories
        .filter((c) => !isZeroDecimal(c.spending))
        .map((c, index) => ({
          name: categoryLabel(c.category),
          value: c.spending,
          color: CHART.series[index % CHART.series.length],
        })),
    [flow.categories],
  );
  const format = useCallback((value: string) => formatMoney(value, currency), [currency]);
  // A category its refunds took below zero has no share of what was spent: shares are of
  // the categories that spent. Money moved to hidden accounts is in its categories as any
  // spending is.
  const spent = useMemo(() => shares.filter((share) => !share.value.startsWith("-")), [shares]);
  const categorised = sumDecimalStrings(spent.map((share) => share.value));
  if (shares.length === 0) {
    return <p className="text-sm text-muted-foreground">No spending in these dates</p>;
  }
  return (
    <div className="flex flex-wrap items-start gap-6">
      <ShareChart shares={spent} format={format} label="Spending by category" />
      <ul className="max-h-64 min-w-48 flex-1 space-y-2 overflow-y-auto pr-1">
        {shares.map((share) => (
          <li key={share.name} className="flex items-baseline justify-between gap-3 text-sm">
            <span className="flex min-w-0 items-center gap-2">
              <span
                className="size-2 shrink-0 rounded-full"
                style={{ backgroundColor: share.color }}
                aria-hidden
              />
              <span className="truncate">{share.name}</span>
            </span>
            <span className="shrink-0 tabular-nums">
              {format(share.value)}
              {!share.value.startsWith("-") && (
                <span className="ml-2 text-muted-foreground">
                  {Math.round(percent(share.value, categorised))}%
                </span>
              )}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

// `initialCurrency`: the currency a link opened the page in, else the last pick or the setting.
export function OverviewPage({ initialCurrency }: { initialCurrency?: string } = {}) {
  const [choice, setChoice] = useState(initialChoice);
  const [currency, setCurrency] = useReportCurrency(initialCurrency);
  const { start, end } = choice.range;
  const bucket = bucketFor(choice.range);
  // Every report waits for the currency, so none is asked for twice.
  const ready = currency !== undefined;

  // Read for its error: the currency falls back to the setting.
  const settings = useQuery(financeSettingsQuery);
  const accounts = useQuery({
    queryKey: ["accounts"],
    queryFn: async () => (await listAccounts({ throwOnError: true })).data,
  });
  const transfers = useQuery({
    queryKey: ["transfers"],
    queryFn: async () => (await listTransfers({ throwOnError: true })).data,
  });
  // The range's series with the close before it, which its change and the cash flow's
  // reconciliation start from: one entry, so the two are always read together, and the close
  // asked for on its own, so the range keeps the series' longest length.
  const opensOn = dayBefore(start);
  const netWorth = useQuery({
    queryKey: ["net-worth", currency, start, end, "with-opening"],
    queryFn: async () => {
      const [opening, series] = await Promise.all([
        getNetWorth({ query: { start: opensOn, end: opensOn, currency }, throwOnError: true }),
        getNetWorth({ query: { start, end, currency }, throwOnError: true }),
      ]);
      return { opened: opening.data[0], points: series.data };
    },
    enabled: ready,
  });
  const holdings = useQuery({
    queryKey: ["holdings", currency, end],
    queryFn: async () =>
      (await getHoldings({ query: { date: end, currency }, throwOnError: true })).data,
    enabled: ready,
  });
  const cashFlow = useQuery({
    queryKey: ["cash-flow", currency, start, end, bucket],
    queryFn: async () =>
      (await getCashFlow({ query: { start, end, bucket, currency }, throwOnError: true })).data,
    enabled: ready,
  });

  // The series has every day of the range, the chart's; the close before it is not drawn.
  const points = netWorth.data?.points ?? [];
  const opened = netWorth.data?.opened;
  const latest = points.at(-1);
  const earlierIncomplete = points.slice(0, -1).filter((p) => p.missing_count > 0).length;
  const change = latest && opened ? subtractDecimalStrings(latest.value, opened.value) : null;
  const openedIncomplete = change !== null && (opened?.missing_count ?? 0) > 0;
  const flow = cashFlow.data;
  const error =
    settings.error ??
    accounts.error ??
    netWorth.error ??
    holdings.error ??
    cashFlow.error;

  const own = (accounts.data ?? []).filter((a) => !a.system);
  const hidden = own.filter((a) => a.excluded_from_reports).length;
  const toReview = (transfers.data ?? []).filter(needsAttention).length;

  // Where the income came from: each effective category's income, largest first, then those
  // below zero (an investment loss), smallest last. Bars are of the largest either way.
  const incomeByCategory = useMemo(
    () =>
      (flow?.categories ?? [])
        .filter((c) => !isZeroDecimal(c.income))
        .sort((a, b) => Number(b.income) - Number(a.income)),
    [flow],
  );
  const largestIncome = Math.max(0, ...incomeByCategory.map((c) => Math.abs(Number(c.income))));
  const reconciliation = flow ? reconciliationParts(flow) : [];
  // A link opens the Income or Spending page on these dates and in this currency.
  const reportSearch = { ...rangeSearch(choice), ...(currency && { currency }) };

  if (accounts.isSuccess && own.length === 0) return <Welcome />;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold tracking-tight">Overview</h1>
        <div className="flex flex-wrap items-end gap-3">
          <RangePicker choice={choice} onChange={setChoice} />
          <CurrencyPicker value={currency} onChange={setCurrency} />
        </div>
      </div>

      {error && <p className="text-sm text-destructive">{errorMessage(error)}</p>}

      {(toReview > 0 || hidden > 0) && (
        <div className="flex flex-wrap gap-2 text-sm">
          {toReview > 0 && (
            <Link
              to="/transfers"
              className="rounded-full border border-warning/40 bg-warning/10 px-3 py-1 text-warning hover:bg-warning/20"
            >
              {toReview === 1 ? "1 transfer needs a look" : `${toReview} transfers need a look`}
            </Link>
          )}
          {hidden > 0 && (
            <Link
              to="/accounts"
              className="rounded-full border px-3 py-1 text-muted-foreground hover:text-foreground"
            >
              {hidden === 1 ? "1 account is hidden from these numbers" : `${hidden} accounts are hidden from these numbers`}
            </Link>
          )}
        </div>
      )}

      <Card>
        <CardHeader>
          <CardDescription>Net worth on {dayLabel(end)}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {latest && (latest.missing_count > 0 || earlierIncomplete > 0 || openedIncomplete) && (
            <Notice>
              {latest.missing_count > 0 && <p>{missingMessage(latest.missing_count)}</p>}
              {earlierIncomplete > 0 && <p>{earlierIncompleteMessage(earlierIncomplete)}</p>}
              {openedIncomplete && <p>{OPENED_INCOMPLETE}</p>}
            </Notice>
          )}
          {currency && latest ? (
            <>
              <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
                <p className="text-4xl font-semibold tracking-tight tabular-nums sm:text-5xl">
                  {formatMoney(latest.value, currency)}
                </p>
                {change !== null && (
                  <p
                    className={`flex items-center gap-1 text-sm tabular-nums ${
                      change.startsWith("-") ? "text-spending" : "text-income"
                    }`}
                  >
                    {change.startsWith("-") ? (
                      <ArrowDownRight className="size-4" aria-hidden />
                    ) : (
                      <ArrowUpRight className="size-4" aria-hidden />
                    )}
                    {formatMoney(change, currency)} since {dayLabel(start)}
                  </p>
                )}
              </div>
              <NetWorthChart points={points} currency={currency} />
            </>
          ) : (
            <p className="text-sm text-muted-foreground">
              {netWorth.isLoading || settings.isPending ? "Loading…" : "No data yet"}
            </p>
          )}
        </CardContent>
      </Card>

      {currency && flow && (
        <>
          {flow.missing_count > 0 && <Notice>{missingFlowMessage(flow.missing_count)}</Notice>}
          <div className="grid gap-4 sm:grid-cols-3">
            <Figure label="Income" value={formatMoney(flow.income, currency)} tone="text-income" />
            <Figure
              label="Spending"
              value={formatMoney(flow.spending, currency)}
              tone="text-spending"
            />
            <Figure
              label="Left over"
              value={formatMoney(flow.net, currency)}
              note={
                Number(flow.income) > 0
                  ? `${Math.round(percent(flow.net, flow.income))}% of income`
                  : undefined
              }
            />
          </div>
          {reconciliation.length > 0 && (
            <p className="text-sm text-muted-foreground">
              Net worth also changed by:{" "}
              {reconciliation
                .map((part) => `${part.label} ${formatMoney(part.amount, currency)}`)
                .join(" · ")}
            </p>
          )}

          <div className="grid gap-4 lg:grid-cols-5">
            <Card className="lg:col-span-3">
              <CardHeader>
                <CardTitle>Income and spending</CardTitle>
                <CardDescription>
                  Transfers between your own accounts are not counted
                </CardDescription>
              </CardHeader>
              <CardContent>
                <CashFlowChart flow={flow} currency={currency} />
              </CardContent>
            </Card>
            <Card className="lg:col-span-2">
              <CardHeader>
                <CardTitle>Spending by category</CardTitle>
              </CardHeader>
              <CardContent>
                <SpendingByCategory flow={flow} currency={currency} />
                <Link
                  to="/spending"
                  search={reportSearch}
                  className="mt-4 inline-block text-sm text-muted-foreground hover:text-foreground"
                >
                  See all spending
                </Link>
              </CardContent>
            </Card>
          </div>
        </>
      )}

      {currency && flow && flow.hidden_accounts.length > 0 && (
        <HiddenAccounts flow={flow} currency={currency} />
      )}

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Where it came from</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            {!flow || !currency || incomeByCategory.length === 0 ? (
              <p className="text-sm text-muted-foreground">No income in these dates</p>
            ) : (
              <ul className="space-y-3">
                {incomeByCategory.map((c) => (
                  <BarRow
                    key={c.category ?? ""}
                    name={categoryLabel(c.category)}
                    amount={formatMoney(c.income, currency)}
                    share={(Math.abs(Number(c.income)) / largestIncome) * 100}
                    color={c.income.startsWith("-") ? CHART.spending : CHART.income}
                  />
                ))}
              </ul>
            )}
            <Link
              to="/income"
              search={reportSearch}
              className="text-sm text-muted-foreground hover:text-foreground"
            >
              See all income
            </Link>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Where it went</CardTitle>
          </CardHeader>
          <CardContent>
            {!flow || !currency || flow.payees.length === 0 ? (
              <p className="text-sm text-muted-foreground">No spending in these dates</p>
            ) : (
              <ul className="space-y-3">
                {flow.payees.map((payee) => (
                  <BarRow
                    key={payee.name}
                    name={payee.name}
                    amount={formatMoney(payee.spending, currency)}
                    share={percent(payee.spending, flow.payees[0].spending)}
                    color={CHART.spending}
                  />
                ))}
              </ul>
            )}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Holdings</CardTitle>
          <CardDescription>What each account held on {dayLabel(end)}</CardDescription>
        </CardHeader>
        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Account</TableHead>
                <TableHead>Instrument</TableHead>
                <TableHead className="text-right">Quantity</TableHead>
                <TableHead className="text-right">Value</TableHead>
                <TableHead>Status</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {groupByAccount(holdings.data ?? []).map((group) => (
                <Fragment key={group[0].account_id}>
                  {group.map((holding, index) => (
                    <TableRow key={holding.instrument_id}>
                      {index === 0 && (
                        <TableCell rowSpan={group.length} className="align-top font-medium">
                          {holding.account_name}
                        </TableCell>
                      )}
                      <TableCell>{holding.symbol}</TableCell>
                      <TableCell className="text-right tabular-nums">
                        {formatQuantity(holding.quantity, MAX_DECIMALS)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {holding.value !== null && currency
                          ? formatMoney(holding.value, currency)
                          : "—"}
                      </TableCell>
                      <TableCell
                        className={holding.status === "ok" ? "text-muted-foreground" : "text-warning"}
                      >
                        {STATUS_LABELS[holding.status]}
                      </TableCell>
                    </TableRow>
                  ))}
                </Fragment>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}
