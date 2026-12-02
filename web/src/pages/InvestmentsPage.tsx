import { useQuery } from "@tanstack/react-query";
import { Fragment, useState } from "react";

import {
  getInvestments,
  type InvestmentGroupOut,
  type InvestmentHoldingOut,
  type InvestmentSaleOut,
  type InvestmentsOut,
} from "../api";
import { CurrencyPicker } from "../components/CurrencyPicker";
import { choiceFrom, RangePicker, type RangeSearch } from "../components/RangePicker";
import { Segmented } from "../components/Segmented";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../components/ui/table";
import { financeSettingsQuery, useReportCurrency } from "../lib/currency";
import { errorMessage } from "../lib/errors";
import { formatMoney, formatQuantity, isZeroDecimal } from "../lib/format";

type GroupBy = InvestmentsOut["group_by"];

// Instruments allow up to 30 decimals; Intl drops the trailing zeros.
const MAX_DECIMALS = 30;

const GROUP_BY: { value: GroupBy; label: string }[] = [
  { value: "account", label: "Account" },
  { value: "kind", label: "Kind" },
];

const KIND_LABELS: Record<InvestmentHoldingOut["kind"], string> = {
  fiat: "Cash",
  equity: "Shares",
  etf: "ETF",
  fund: "Fund",
  bond: "Bond",
  crypto: "Crypto",
  option: "Option",
  cfd: "CFD",
  other: "Other",
};

const STATUS_LABELS: Record<InvestmentHoldingOut["status"], string> = {
  ok: "OK",
  missing_price: "Missing price",
  missing_fx: "Missing FX rate",
};

// As the Overview words it for net worth.
function missingMessage(count: number): string {
  return count === 1
    ? "1 item is missing a price or FX rate and is excluded from the totals"
    : `${count} items are missing a price or FX rate and are excluded from the totals`;
}

function tone(amount: string): string {
  if (isZeroDecimal(amount)) return "";
  return amount.startsWith("-") ? "text-spending" : "text-income";
}

// Some of the quantity has a cost no one knows; the footnote under the table says why.
function Mark() {
  return <span className="text-warning">*</span>;
}

function Unknown() {
  return (
    <span className="text-muted-foreground">
      <span>unknown</span>
      <Mark />
    </span>
  );
}

function Money({
  value,
  currency,
  marked = false,
}: {
  value: string;
  currency: string;
  marked?: boolean;
}) {
  return (
    <>
      {formatMoney(value, currency)}
      {marked && <Mark />}
    </>
  );
}

function Gain({ value, currency }: { value: string | null; currency: string }) {
  if (value === null) return <span className="text-muted-foreground">—</span>;
  return <span className={tone(value)}>{formatMoney(value, currency)}</span>;
}

function Fees({ value, currency }: { value: string; currency: string }) {
  return (
    <span className="text-muted-foreground">
      {isZeroDecimal(value) ? "—" : formatMoney(value, currency)}
    </span>
  );
}

function Figure({
  label,
  value,
  marked = false,
}: {
  label: string;
  value: string;
  marked?: boolean;
}) {
  return (
    <div>
      <p className="text-sm text-muted-foreground">{label}</p>
      <p className="text-2xl font-semibold tabular-nums">
        {value}
        {marked && <Mark />}
      </p>
    </div>
  );
}

// The totals' cost and since bought are the part of known cost; value is all of it.
function unknownCostMessage(total: InvestmentsOut["total"], currency: string): string {
  const count = total.unknown_cost_count;
  const holdings =
    count === 1
      ? "1 holding has some of its quantity at unknown cost"
      : `${count} holdings have some of their quantity at unknown cost`;
  return (
    `${holdings}. Cost and since bought cover only the part of known cost, worth ` +
    `${formatMoney(total.known_value, currency)} of the ${formatMoney(total.value, currency)} value.`
  );
}

function GroupRow({
  group,
  label,
  currency,
}: {
  group: InvestmentGroupOut;
  label: string;
  currency: string;
}) {
  // Cost and since bought are of the known part; value is all of it.
  const partlyUnknown = group.unknown_cost_count > 0;
  return (
    <TableRow className="bg-muted/40 font-medium hover:bg-muted/40">
      <TableCell>{label}</TableCell>
      <TableCell />
      <TableCell className="text-right tabular-nums">
        <Money value={group.cost} currency={currency} marked={partlyUnknown} />
      </TableCell>
      <TableCell className="text-right tabular-nums">{formatMoney(group.value, currency)}</TableCell>
      <TableCell className="text-right tabular-nums">
        <Gain value={group.gain_since_bought} currency={currency} />
        {partlyUnknown && <Mark />}
      </TableCell>
      <TableCell className="text-right tabular-nums">
        <Gain value={group.range_gain} currency={currency} />
      </TableCell>
      <TableCell className="text-right tabular-nums">
        <Fees value={group.range_fees} currency={currency} />
      </TableCell>
    </TableRow>
  );
}

// A security: its cost, value and gain since bought. Money: its quantity and FX gain only.
function HoldingRow({
  holding,
  currency,
  showAccount,
}: {
  holding: InvestmentHoldingOut;
  currency: string;
  showAccount: boolean;
}) {
  const money = holding.category === "fx";
  const partlyUnknown = !isZeroDecimal(holding.unknown_quantity);
  return (
    <TableRow>
      <TableCell className="pl-6">
        <span className="block">{money ? `${holding.symbol} cash` : holding.symbol}</span>
        {showAccount && (
          <span className="block text-xs text-muted-foreground">{holding.account_name}</span>
        )}
      </TableCell>
      <TableCell className="text-right tabular-nums">
        {formatQuantity(holding.quantity, MAX_DECIMALS)}
        {partlyUnknown && (
          <span className="block text-xs text-muted-foreground">
            {formatQuantity(holding.unknown_quantity, MAX_DECIMALS)} of unknown cost
          </span>
        )}
      </TableCell>
      {money ? (
        <>
          <TableCell />
          <TableCell />
          <TableCell />
        </>
      ) : (
        <>
          <TableCell className="text-right tabular-nums">
            {holding.cost === null ? (
              <Unknown />
            ) : (
              <Money value={holding.cost} currency={currency} marked={partlyUnknown} />
            )}
          </TableCell>
          <TableCell className="text-right tabular-nums">
            {holding.value === null ? (
              <span className="text-warning">{STATUS_LABELS[holding.status]}</span>
            ) : (
              formatMoney(holding.value, currency)
            )}
          </TableCell>
          <TableCell className="text-right tabular-nums">
            {holding.cost === null ? (
              <Unknown />
            ) : holding.gain_since_bought === null ? (
              <span className="text-muted-foreground">—</span>
            ) : (
              <>
                <span className={tone(holding.gain_since_bought)}>
                  {formatMoney(holding.gain_since_bought, currency)}
                </span>
                {partlyUnknown && <Mark />}
                {holding.gain_since_bought_pct !== null && (
                  <span className="block text-xs text-muted-foreground">
                    {formatQuantity(holding.gain_since_bought_pct, 1)}%
                  </span>
                )}
              </>
            )}
          </TableCell>
        </>
      )}
      <TableCell className="text-right tabular-nums">
        <Gain value={holding.range_gain} currency={currency} />
        {money && <span className="ml-1 text-xs text-muted-foreground">FX</span>}
      </TableCell>
      <TableCell className="text-right tabular-nums">
        <Fees value={holding.range_fees} currency={currency} />
      </TableCell>
    </TableRow>
  );
}

function HoldingsTable({ report }: { report: InvestmentsOut }) {
  const byKind = report.group_by === "kind";
  // A group's key is a holding's account id or kind: account names can repeat.
  const keyOf = (holding: InvestmentHoldingOut) => (byKind ? holding.kind : holding.account_id);
  const labelOf = (group: InvestmentGroupOut) =>
    byKind ? (KIND_LABELS[group.key as InvestmentHoldingOut["kind"]] ?? group.name) : group.name;
  const marked = report.holdings.some(
    (h) => h.category !== "fx" && !isZeroDecimal(h.unknown_quantity),
  );
  if (report.holdings.length === 0) {
    return <p className="text-sm text-muted-foreground">No holdings in these dates</p>;
  }
  return (
    <div className="space-y-3">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Holding</TableHead>
            <TableHead className="text-right">Quantity</TableHead>
            <TableHead className="text-right">Cost</TableHead>
            <TableHead className="text-right">Value</TableHead>
            <TableHead className="text-right">Since bought</TableHead>
            <TableHead className="text-right">This range</TableHead>
            <TableHead className="text-right">Fees</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {report.groups.map((group) => (
            <Fragment key={group.key}>
              <GroupRow group={group} label={labelOf(group)} currency={report.currency} />
              {report.holdings
                .filter((holding) => keyOf(holding) === group.key)
                .map((holding) => (
                  <HoldingRow
                    key={`${holding.account_id}-${holding.instrument_id}`}
                    holding={holding}
                    currency={report.currency}
                    showAccount={byKind}
                  />
                ))}
            </Fragment>
          ))}
        </TableBody>
      </Table>
      {marked && (
        <p className="text-sm text-muted-foreground">
          <Mark /> Some or all of the holding came in at unknown cost: an opening balance, a move in
          from outside your accounts, or shares a corporate action brought in. Cost and gain since
          bought cover only the part of known cost.
        </p>
      )}
    </div>
  );
}

function SalesTable({ sales, currency }: { sales: InvestmentSaleOut[]; currency: string }) {
  if (sales.length === 0) {
    return <p className="text-sm text-muted-foreground">Nothing sold in these dates</p>;
  }
  const marked = sales.some((sale) => !isZeroDecimal(sale.unknown_share));
  return (
    <div className="space-y-3">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Date</TableHead>
            <TableHead>Holding</TableHead>
            <TableHead className="text-right">Quantity</TableHead>
            <TableHead className="text-right">Proceeds</TableHead>
            <TableHead className="text-right">Cost</TableHead>
            <TableHead className="text-right">Realised</TableHead>
            <TableHead className="text-right">Fees</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {sales.map((sale) => {
            const partlyUnknown = !isZeroDecimal(sale.unknown_share);
            return (
              <TableRow key={`${sale.transaction_id}-${sale.account_id}-${sale.instrument_id}`}>
                <TableCell className="whitespace-nowrap">{sale.booking_date}</TableCell>
                <TableCell>
                  {sale.symbol} · {sale.account_name}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {formatQuantity(sale.quantity, MAX_DECIMALS)}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {sale.proceeds === null ? (
                    <span className="text-warning">No price</span>
                  ) : (
                    formatMoney(sale.proceeds, currency)
                  )}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {sale.cost === null ? (
                    <Unknown />
                  ) : (
                    <Money value={sale.cost} currency={currency} marked={partlyUnknown} />
                  )}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {sale.realised === null ? (
                    <Unknown />
                  ) : (
                    <>
                      <span className={tone(sale.realised)}>
                        {formatMoney(sale.realised, currency)}
                      </span>
                      {partlyUnknown && <Mark />}
                    </>
                  )}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  <Fees value={sale.fees} currency={currency} />
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      {marked && (
        <p className="text-sm text-muted-foreground">
          <Mark /> Some or all of it was sold from quantity of unknown cost. Cost and realised
          cover only the part of known cost.
        </p>
      )}
    </div>
  );
}

// `initialRange`, `initialCurrency`: what a link opened the page on, else the defaults.
export function InvestmentsPage({
  initialRange = {},
  initialCurrency,
}: {
  initialRange?: RangeSearch;
  initialCurrency?: string;
}) {
  const [currency, setCurrency] = useReportCurrency(initialCurrency);
  const [choice, setChoice] = useState(() => choiceFrom(initialRange));
  const [groupBy, setGroupBy] = useState<GroupBy>("account");
  const { start, end } = choice.range;

  // Read for its error: the currency falls back to the setting.
  const settings = useQuery(financeSettingsQuery);
  const report = useQuery({
    queryKey: ["investments", currency, start, end, groupBy],
    queryFn: async () =>
      (
        await getInvestments({
          query: { start, end, currency: currency!, group_by: groupBy },
          throwOnError: true,
        })
      ).data,
    enabled: currency !== undefined,
  });

  const data = report.data;
  const partlyUnknown = data !== undefined && data.total.unknown_cost_count > 0;
  const error = settings.error ?? report.error;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold tracking-tight">Investments</h1>
        <div className="flex flex-wrap items-end gap-3">
          <RangePicker choice={choice} onChange={setChoice} />
          <CurrencyPicker value={currency} onChange={setCurrency} />
          <Segmented label="Group by" value={groupBy} options={GROUP_BY} onChange={setGroupBy} />
        </div>
      </div>

      {error && <p className="text-sm text-destructive">{errorMessage(error)}</p>}

      {data && (
        <>
          {data.missing_count > 0 && (
            <div
              role="status"
              className="rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-warning"
            >
              {missingMessage(data.missing_count)}
            </div>
          )}
          <div className="flex flex-wrap gap-10">
            <Figure label="Value" value={formatMoney(data.total.value, data.currency)} />
            <Figure
              label="Cost"
              value={formatMoney(data.total.cost, data.currency)}
              marked={partlyUnknown}
            />
            <Figure
              label="Since bought"
              value={formatMoney(data.total.gain_since_bought, data.currency)}
              marked={partlyUnknown}
            />
            <Figure label="This range" value={formatMoney(data.total.range_gain, data.currency)} />
            {!isZeroDecimal(data.total.range_fees) && (
              <Figure label="Fees" value={formatMoney(data.total.range_fees, data.currency)} />
            )}
          </div>
          {partlyUnknown && (
            <p className="text-sm text-muted-foreground">
              <Mark /> {unknownCostMessage(data.total, data.currency)}
            </p>
          )}

          <Card>
            <CardHeader>
              <CardTitle>Holdings</CardTitle>
              <CardDescription>
                Cost is the average cost of what is held; this range is what each holding gained,
                fees taken off, as the Income page counts it when no price or FX rate is missing
              </CardDescription>
            </CardHeader>
            <CardContent>
              <HoldingsTable report={data} />
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Sold in this range</CardTitle>
            </CardHeader>
            <CardContent>
              <SalesTable sales={data.sales} currency={data.currency} />
            </CardContent>
          </Card>
        </>
      )}
    </div>
  );
}
