import type { AccountOut, HoldingOut, InstrumentOut } from "../api";
import { isZeroDecimal, sumDecimalStrings } from "./format";

export type AllocationBy = "kind" | "institution" | "account" | "currency";

// An instrument kind as a class of asset: money held is cash, whatever its currency.
const KIND_LABELS: Record<InstrumentOut["kind"], string> = {
  fiat: "Cash",
  equity: "Stocks",
  etf: "ETFs",
  fund: "Funds",
  bond: "Bonds",
  crypto: "Crypto",
  option: "Options",
  cfd: "CFDs",
  other: "Other",
};

// What a holding's group is looked up in.
export type AllocationLookup = {
  instruments: ReadonlyMap<string, InstrumentOut>;
  accounts: ReadonlyMap<string, AccountOut>;
};

export type AllocationGroup = {
  key: string;
  name: string;
  value: string; // the sum of its valued holdings, in the report currency; may be negative
  symbols: string[]; // what it holds, each once, in the order first met
  children: AllocationGroup[]; // the same holdings by the second dimension; none without one
};

export type Allocation = {
  groups: AllocationGroup[]; // largest first, most owed last
  total: string; // every valued holding: net worth
  // The deepest groups shown, above and below zero: a group nets its parts, so what is held
  // and owed is read where nothing is netted that the page shows apart.
  held: string;
  owed: string; // zero or below
  missing: HoldingOut[]; // left out for lack of a price or an FX rate
};

// What the groups above zero add up to: the whole a group's share is of, among its siblings.
export function heldOf(groups: readonly AllocationGroup[]): string {
  return sumDecimalStrings(groups.filter((g) => isAboveZero(g.value)).map((g) => g.value));
}

export function isAboveZero(value: string): boolean {
  return !value.startsWith("-") && !isZeroDecimal(value);
}

// The group a holding falls in. A currency is the holding's own when it is money, else the
// one its price is in; an instrument the list lacks is Other; an account without an
// institution is under No institution.
function groupOf(
  holding: HoldingOut,
  by: AllocationBy,
  { instruments, accounts }: AllocationLookup,
): { key: string; name: string } {
  if (by === "account") return { key: holding.account_id, name: holding.account_name };
  if (by === "institution") {
    const account = accounts.get(holding.account_id);
    return account?.institution_entity_id && account.institution_name
      ? { key: account.institution_entity_id, name: account.institution_name }
      : { key: "none", name: "No institution" };
  }
  const instrument = instruments.get(holding.instrument_id);
  if (by === "kind") {
    const kind = instrument?.kind ?? "other";
    return { key: kind, name: KIND_LABELS[kind] };
  }
  const currencyId =
    instrument?.kind === "fiat" ? holding.instrument_id : holding.price_currency_id;
  const currency = currencyId ? instruments.get(currencyId) : undefined;
  return currency
    ? { key: currency.id, name: currency.symbol }
    : { key: "unknown", name: "Unknown" };
}

// Valued holdings summed by the first dimension, each group's by the rest. A group that nets
// to zero is dropped unless it has parts that don't: those balances are shown.
function group(
  holdings: readonly HoldingOut[],
  [by, ...then]: readonly AllocationBy[],
  lookup: AllocationLookup,
): AllocationGroup[] {
  if (by === undefined) return [];
  const parts = new Map<string, { name: string; holdings: HoldingOut[] }>();
  for (const holding of holdings) {
    const { key, name } = groupOf(holding, by, lookup);
    const part = parts.get(key) ?? { name, holdings: [] };
    part.holdings.push(holding);
    parts.set(key, part);
  }
  return [...parts.entries()]
    .map(([key, part]) => ({
      key,
      name: part.name,
      value: sumDecimalStrings(part.holdings.map((h) => h.value ?? "0")),
      symbols: [...new Set(part.holdings.map((h) => h.symbol))],
      children: group(part.holdings, then, lookup),
    }))
    .filter((g) => !isZeroDecimal(g.value) || g.children.length > 0)
    .sort((a, b) => Number(b.value) - Number(a.value) || a.name.localeCompare(b.name));
}

// Valued holdings by the dimensions, the first one's groups at the top. A holding with no
// value is in `missing`, as net worth leaves it out.
export function allocate(
  holdings: readonly HoldingOut[],
  by: readonly AllocationBy[],
  lookup: AllocationLookup,
): Allocation {
  const valued = holdings.filter((h) => h.status === "ok" && h.value !== null);
  const groups = group(valued, by, lookup);
  const shown = groups.flatMap((g) => (g.children.length > 0 ? g.children : [g]));
  return {
    groups,
    total: sumDecimalStrings(groups.map((g) => g.value)),
    held: heldOf(shown),
    owed: sumDecimalStrings(shown.filter((g) => g.value.startsWith("-")).map((g) => g.value)),
    missing: holdings.filter((h) => !valued.includes(h)),
  };
}
