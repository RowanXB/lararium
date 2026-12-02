import { expect, it } from "vitest";

import type { AccountOut, HoldingOut, InstrumentOut } from "../api";
import { allocate } from "./allocation";

function instrument(id: string, symbol: string, kind: InstrumentOut["kind"]): InstrumentOut {
  return {
    id,
    symbol,
    kind,
    name: symbol,
    decimals: 2,
    quote_instrument_id: null,
    hidden: false,
    identifiers: [],
  };
}

const INSTRUMENTS = new Map(
  [
    instrument("gbp", "GBP", "fiat"),
    instrument("usd", "USD", "fiat"),
    instrument("vwrl", "VWRL", "etf"),
    instrument("aapl", "AAPL", "equity"),
    instrument("btc", "BTC", "crypto"),
  ].map((i) => [i.id, i]),
);

// Bank and Card are at one institution; Wallet has none.
const ACCOUNTS = new Map(
  (
    [
      ["bank", "e1", "Northbank"],
      ["card", "e1", "Northbank"],
      ["broker", "e2", "Brokerage"],
      ["wallet", null, null],
    ] as const
  ).map(([id, entity, name]) => [
    id,
    { id, institution_entity_id: entity, institution_name: name } as AccountOut,
  ]),
);
const LOOKUP = { instruments: INSTRUMENTS, accounts: ACCOUNTS };

function holding(
  account: string,
  instrumentId: string,
  value: string | null,
  priceCurrency: string | null = instrumentId,
): HoldingOut {
  return {
    account_id: account,
    account_name: account.toUpperCase(),
    instrument_id: instrumentId,
    symbol: INSTRUMENTS.get(instrumentId)?.symbol ?? "?",
    quantity: "1",
    unit_price: value,
    price_currency_id: priceCurrency,
    fx_rate: "1",
    value,
    status: value === null ? "missing_price" : "ok",
  };
}

const HOLDINGS = [
  holding("bank", "gbp", "1200.50"),
  holding("bank", "usd", "300.25"),
  holding("broker", "vwrl", "5000.00", "gbp"),
  holding("broker", "aapl", "2000.00", "usd"),
  holding("broker", "usd", "-500.00"),
  holding("wallet", "btc", null, null),
];

it("test groups valued holdings by asset class, largest first", () => {
  const result = allocate(HOLDINGS, ["kind"], LOOKUP);

  expect(result.groups.map((g) => [g.name, g.value, g.symbols])).toEqual([
    ["ETFs", "5000.00", ["VWRL"]],
    ["Stocks", "2000.00", ["AAPL"]],
    ["Cash", "1000.75", ["GBP", "USD"]],
  ]);
  expect(result.total).toBe("8000.75");
  // Grouped by class, the broker's -500 USD nets into Cash: nothing shown is owed.
  expect([result.held, result.owed]).toEqual(["8000.75", "0"]);
  expect(result.missing.map((h) => h.symbol)).toEqual(["BTC"]);
});

it("test groups by account, and a group below zero is not held", () => {
  const result = allocate(
    [...HOLDINGS, holding("card", "gbp", "-900.00")],
    ["account"],
    LOOKUP,
  );

  expect(result.groups.map((g) => [g.name, g.value])).toEqual([
    ["BROKER", "6500.00"],
    ["BANK", "1500.75"],
    ["CARD", "-900.00"],
  ]);
  expect(result.total).toBe("7100.75");
  expect([result.held, result.owed]).toEqual(["8000.75", "-900.00"]);
});

it("test groups money by its own currency and other assets by their price's", () => {
  const result = allocate(HOLDINGS, ["currency"], LOOKUP);

  expect(result.groups.map((g) => [g.name, g.value, g.symbols])).toEqual([
    ["GBP", "6200.50", ["GBP", "VWRL"]],
    ["USD", "1800.25", ["USD", "AAPL"]],
  ]);
});

it("test an instrument the list lacks is Other, and a group netting to zero is dropped", () => {
  const unknown = { ...holding("broker", "xyz", "10.00", null), symbol: "XYZ" };
  const result = allocate(
    [unknown, holding("bank", "gbp", "5.00"), holding("bank", "gbp", "-5.00")],
    ["kind"],
    LOOKUP,
  );

  expect(result.groups.map((g) => [g.name, g.value])).toEqual([["Other", "10.00"]]);
  expect(allocate([unknown], ["currency"], LOOKUP).groups[0].name).toBe("Unknown");
});

it("test groups by institution, an account without one under No institution", () => {
  const result = allocate(
    [...HOLDINGS, holding("card", "gbp", "-200.00"), holding("wallet", "gbp", "50.00")],
    ["institution"],
    LOOKUP,
  );

  expect(result.groups.map((g) => [g.name, g.value])).toEqual([
    ["Brokerage", "6500.00"],
    ["Northbank", "1300.75"],
    ["No institution", "50.00"],
  ]);
});

it("test a second dimension splits each group, its parts summing to it", () => {
  const result = allocate(HOLDINGS, ["kind", "account"], LOOKUP);

  expect(
    result.groups.map((g) => [g.name, g.value, g.children.map((c) => [c.name, c.value])]),
  ).toEqual([
    ["ETFs", "5000.00", [["BROKER", "5000.00"]]],
    ["Stocks", "2000.00", [["BROKER", "2000.00"]]],
    ["Cash", "1000.75", [["BANK", "1500.75"], ["BROKER", "-500.00"]]],
  ]);
  expect(allocate(HOLDINGS, ["kind"], LOOKUP).groups[0].children).toEqual([]);
});

it("test held and owed are of the parts shown, not of the groups netting them", () => {
  const result = allocate(HOLDINGS, ["kind", "account"], LOOKUP);

  // Cash nets the broker's -500 USD, which its parts show apart.
  expect([result.total, result.held, result.owed]).toEqual(["8000.75", "8500.75", "-500.00"]);
});

it("test a group netting to zero is kept while it has parts that don't", () => {
  const result = allocate(
    [holding("bank", "gbp", "500.00"), holding("card", "gbp", "-500.00")],
    ["kind", "account"],
    LOOKUP,
  );

  expect(
    result.groups.map((g) => [g.name, g.value, g.children.map((c) => [c.name, c.value])]),
  ).toEqual([["Cash", "0.00", [["BANK", "500.00"], ["CARD", "-500.00"]]]]);
  expect([result.total, result.held, result.owed]).toEqual(["0.00", "500.00", "-500.00"]);
  // By class alone it is one balance of nothing, and dropped.
  expect(
    allocate([holding("bank", "gbp", "500.00"), holding("card", "gbp", "-500.00")], ["kind"], LOOKUP)
      .groups,
  ).toEqual([]);
});
