import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useCallback, useMemo, useState } from "react";

import { getHoldings, type HoldingOut, listAccounts, listInstruments } from "../api";
import { type Share, ShareChart } from "../components/charts/ShareChart";
import { CurrencyPicker } from "../components/CurrencyPicker";
import { Segmented } from "../components/Segmented";
import { TextField } from "../components/TextField";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../components/ui/card";
import {
  allocate,
  type AllocationBy,
  type AllocationGroup,
  heldOf,
  isAboveZero,
} from "../lib/allocation";
import { financeSettingsQuery, useReportCurrency } from "../lib/currency";
import { todayForInput } from "../lib/dates";
import { errorMessage } from "../lib/errors";
import { formatMoney, isZeroDecimal, negateDecimalString } from "../lib/format";
import { dayLabel } from "../lib/range";
import { CHART } from "../lib/theme";

const GROUP_BY: { value: AllocationBy; label: string }[] = [
  { value: "kind", label: "Asset class" },
  { value: "institution", label: "Institution" },
  { value: "account", label: "Account" },
  { value: "currency", label: "Currency" },
];

// The second dimension: none, or any but the first.
type ThenBy = AllocationBy | "none";
const thenOptions = (by: AllocationBy): { value: ThenBy; label: string }[] => [
  { value: "none", label: "Nothing" },
  ...GROUP_BY.filter((option) => option.value !== by),
];

const MISSING_LABELS: Record<HoldingOut["status"], string> = {
  ok: "",
  missing_price: "no price",
  missing_fx: "no FX rate",
};

// A share of a whole as a percentage, for a label: an approximation, so a float is fine;
// the amounts beside it stay exact strings.
function percent(part: string, whole: string): number {
  const total = Number(whole);
  return total > 0 ? (Number(part) / total) * 100 : 0;
}

function MissingNotice({ missing }: { missing: HoldingOut[] }) {
  return (
    <div
      role="status"
      className="space-y-1 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-warning"
    >
      <p>
        {missing.length === 1
          ? "1 holding is left out for lack of a price or an FX rate:"
          : `${missing.length} holdings are left out for lack of a price or an FX rate:`}{" "}
        {missing
          .map((h) => `${h.symbol} in ${h.account_name} (${MISSING_LABELS[h.status]})`)
          .join(", ")}
      </p>
      <Link to="/prices" className="underline underline-offset-2 hover:text-foreground">
        Add a price
      </Link>
    </div>
  );
}

// A group's amount and its share of the whole it is in; one not above zero has no share.
function Amount({ value, whole, currency }: { value: string; whole: string; currency: string }) {
  const share = isAboveZero(value) && isAboveZero(whole);
  return (
    <span className="shrink-0 text-right tabular-nums">
      <span className={value.startsWith("-") ? "text-spending" : undefined}>
        {formatMoney(value, currency)}
      </span>
      <span className="ml-2 inline-block w-10 text-muted-foreground">
        {share ? `${Math.round(percent(value, whole))}%` : ""}
      </span>
    </span>
  );
}

function GroupRow({
  group,
  color,
  whole,
  currency,
}: {
  group: AllocationGroup;
  color: string;
  whole: string;
  currency: string;
}) {
  // A part's share is of the group's parts above zero, as a group's is of the groups'.
  const held = heldOf(group.children);
  return (
    <li className="py-2 text-sm first:pt-0 last:pb-0">
      <div className="flex items-baseline justify-between gap-3">
        <span className="flex min-w-0 items-baseline gap-2">
          <span
            className="size-2 shrink-0 translate-y-[-1px] rounded-full border"
            // A group not above zero is not in the ring: an open dot, never a ring colour.
            style={
              isAboveZero(group.value)
                ? { backgroundColor: color, borderColor: color }
                : { borderColor: group.value.startsWith("-") ? CHART.spending : CHART.text }
            }
            aria-hidden
          />
          <span className="min-w-0">
            <span className="block truncate font-medium">{group.name}</span>
            {group.children.length === 0 && (
              <span className="block truncate text-muted-foreground">
                {group.symbols.join(", ")}
              </span>
            )}
          </span>
        </span>
        <Amount value={group.value} whole={whole} currency={currency} />
      </div>
      {group.children.length > 0 && (
        <ul aria-label={group.name} className="mt-1.5 space-y-1 border-l pl-3 ml-1">
          {group.children.map((child) => (
            <li key={child.key} className="flex items-baseline justify-between gap-3">
              <span className="min-w-0">
                <span className="block truncate">{child.name}</span>
                <span className="block truncate text-xs text-muted-foreground">
                  {child.symbols.join(", ")}
                </span>
              </span>
              <Amount value={child.value} whole={held} currency={currency} />
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

// `initialCurrency`: the currency a link opened the page in, else the last pick or the setting.
export function AssetsPage({ initialCurrency }: { initialCurrency?: string } = {}) {
  const [day, setDay] = useState(todayForInput);
  const [by, setBy] = useState<AllocationBy>("kind");
  const [thenBy, setThenBy] = useState<ThenBy>("none");
  const pickBy = (value: AllocationBy) => {
    setBy(value);
    if (value === thenBy) setThenBy("none");
  };
  const [currency, setCurrency] = useReportCurrency(initialCurrency);

  const settings = useQuery(financeSettingsQuery);
  // Under "holdings", so what refreshes the holdings after a write refreshes this; one
  // request, so a refresh never waits on (and reuses) a read started before the write.
  const holdings = useQuery({
    queryKey: ["holdings", "assets", currency, day],
    queryFn: async () =>
      (await getHoldings({ query: { date: day, currency }, throwOnError: true })).data,
    enabled: currency !== undefined && day !== "",
  });
  // The accounts and instruments the holdings are grouped by, read after each read of the
  // holdings: every account and instrument they name is in the lists, one a sync just added
  // too. The last lists stand in while the next load.
  const lookup = useQuery({
    queryKey: ["assets-lookup", holdings.dataUpdatedAt],
    queryFn: async () => {
      const [accounts, instruments] = await Promise.all([
        listAccounts({ throwOnError: true }),
        listInstruments({ query: { include_hidden: true }, throwOnError: true }),
      ]);
      return {
        instruments: new Map(instruments.data.map((i) => [i.id, i])),
        accounts: new Map(accounts.data.map((a) => [a.id, a])),
      };
    },
    enabled: holdings.data !== undefined,
    placeholderData: keepPreviousData,
  });
  const error = settings.error ?? holdings.error ?? lookup.error;
  // Once the currency is known the page waits on its own reads, not on the setting.
  const failed = currency === undefined ? settings.isError : holdings.isError || lookup.isError;

  const allocation = useMemo(
    () =>
      holdings.data &&
      lookup.data &&
      allocate(holdings.data, thenBy === "none" ? [by] : [by, thenBy], lookup.data),
    [holdings.data, lookup.data, by, thenBy],
  );
  // Each group above zero keeps its colour in the ring and the list; the rest get none.
  const colored = useMemo(
    () =>
      (allocation?.groups ?? []).map((group, index) => ({
        group,
        color: CHART.series[index % CHART.series.length],
      })),
    [allocation],
  );
  const shares: Share[] = useMemo(
    () =>
      colored
        .filter(({ group }) => isAboveZero(group.value))
        .map(({ group, color }) => ({ name: group.name, value: group.value, color })),
    [colored],
  );
  const format = useCallback(
    (value: string) => (currency ? formatMoney(value, currency) : value),
    [currency],
  );

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold tracking-tight">Assets</h1>
        <div className="flex flex-wrap items-end gap-3">
          <TextField label="On" type="date" value={day} onChange={setDay} />
          <CurrencyPicker value={currency} onChange={setCurrency} />
        </div>
      </div>

      {error && <p className="text-sm text-destructive">{errorMessage(error)}</p>}
      {allocation && allocation.missing.length > 0 && (
        <MissingNotice missing={allocation.missing} />
      )}

      <Card>
        <CardHeader>
          <CardTitle>Where your money is</CardTitle>
          <CardDescription>
            {day ? `What you held on ${dayLabel(day)}` : "Pick a day"}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-6">
          <div className="flex flex-wrap gap-x-6 gap-y-3">
            <Segmented label="Group by" value={by} options={GROUP_BY} onChange={pickBy} />
            <Segmented
              label="Then by"
              value={thenBy}
              options={thenOptions(by)}
              onChange={setThenBy}
            />
          </div>
          {!allocation || !currency ? (
            <p className="text-sm text-muted-foreground">
              {/* Waiting for the currency, the holdings wait too: still loading. */}
              {day === ""
                ? "Pick a day"
                : failed
                  ? "No data yet"
                  : "Loading…"}
            </p>
          ) : allocation.groups.length === 0 ? (
            <p className="text-sm text-muted-foreground">Nothing held on this day</p>
          ) : (
            <>
              <div className="flex flex-wrap gap-x-8 gap-y-2">
                <div>
                  <p className="text-sm text-muted-foreground">Net worth</p>
                  <p className="text-2xl font-semibold tabular-nums">
                    {formatMoney(allocation.total, currency)}
                  </p>
                </div>
                {!isZeroDecimal(allocation.owed) && (
                  <>
                    <div>
                      <p className="text-sm text-muted-foreground">Held</p>
                      <p className="text-2xl font-semibold tabular-nums">
                        {formatMoney(allocation.held, currency)}
                      </p>
                    </div>
                    <div>
                      <p className="text-sm text-muted-foreground">Owed</p>
                      <p className="text-2xl font-semibold tabular-nums text-spending">
                        {formatMoney(negateDecimalString(allocation.owed), currency)}
                      </p>
                    </div>
                  </>
                )}
              </div>
              <div className="flex flex-wrap items-start gap-8">
                {shares.length > 0 && (
                  <ShareChart shares={shares} format={format} label="Where your money is" />
                )}
                <ul aria-label="Groups" className="min-w-64 flex-1 divide-y">
                  {colored.map(({ group, color }) => (
                    <GroupRow
                      key={group.key}
                      group={group}
                      color={color}
                      currency={currency}
                      // Shares are of the groups above zero.
                      whole={heldOf(allocation.groups)}
                    />
                  ))}
                </ul>
              </div>
            </>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
