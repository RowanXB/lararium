import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import { getInvestments, listInstruments } from "../api";
import type { RangeSearch } from "../components/RangePicker";
import { presetRange } from "../lib/range";
import { InvestmentsPage } from "./InvestmentsPage";

const HOLDING = {
  account_id: "a1",
  account_name: "Broker",
  instrument_id: "i1",
  symbol: "VWRL",
  kind: "etf",
  quantity: "120",
  cost: "9400.00",
  unknown_quantity: "0",
  value: "11050.00",
  gain_since_bought: "1650.00",
  gain_since_bought_pct: "17.553191489362",
  range_gain: "310.00",
  range_fees: "4.00",
  category: "investment",
  status: "ok",
};
const CASH = {
  ...HOLDING,
  instrument_id: "i2",
  symbol: "USD",
  kind: "fiat",
  quantity: "250.00",
  cost: null,
  value: null,
  gain_since_bought: null,
  gain_since_bought_pct: null,
  range_gain: "-6.20",
  range_fees: "0",
  category: "fx",
};
const BTC = {
  ...HOLDING,
  account_id: "a2",
  account_name: "Cold wallet",
  instrument_id: "i3",
  symbol: "BTC",
  kind: "crypto",
  quantity: "0.4",
  cost: "8000.00",
  value: "14200.00",
  gain_since_bought: "6200.00",
  gain_since_bought_pct: "77.5",
  range_gain: "-900.00",
  range_fees: "0",
};
// Wholly of unknown cost: an opening balance.
const ETH = {
  ...BTC,
  instrument_id: "i4",
  symbol: "ETH",
  quantity: "1.2",
  cost: null,
  unknown_quantity: "1.2",
  value: "2900.00",
  gain_since_bought: null,
  gain_since_bought_pct: null,
  range_gain: "120.00",
};
// Cost, known value and since bought are of the known part: ETH's value is in value only.
const TOTALS = {
  value: "28150.00",
  cost: "17400.00",
  known_value: "25250.00",
  gain_since_bought: "7850.00",
  unknown_cost_count: 1,
  range_gain: "-476.20",
  range_fees: "4.00",
};
const SALE = {
  transaction_id: "t1",
  booking_date: "2026-10-04",
  account_id: "a1",
  account_name: "Broker",
  instrument_id: "i1",
  symbol: "VWRL",
  quantity: "10",
  proceeds: "980.00",
  cost: "790.00",
  realised: "190.00",
  fees: "1.00",
  unknown_share: "0",
};
const REPORT = {
  start: "2026-08-31",
  end: "2026-11-28",
  currency: "GBP",
  group_by: "account",
  holdings: [HOLDING, CASH, BTC, ETH],
  sales: [SALE],
  groups: [
    {
      key: "a1",
      name: "Broker",
      cost: "9400.00",
      value: "11050.00",
      known_value: "11050.00",
      gain_since_bought: "1650.00",
      unknown_cost_count: 0,
      range_gain: "303.80",
      range_fees: "4.00",
    },
    {
      key: "a2",
      name: "Cold wallet",
      cost: "8000.00",
      value: "17100.00",
      known_value: "14200.00",
      gain_since_bought: "6200.00",
      unknown_cost_count: 1,
      range_gain: "-780.00",
      range_fees: "0",
    },
  ],
  total: TOTALS,
  missing_count: 0,
};

vi.mock("@tanstack/react-router", () => ({ useNavigate: () => vi.fn() }));
vi.mock("../api", () => ({
  getInvestments: vi.fn(),
  listInstruments: vi.fn(),
  getFinanceSettings: vi.fn(async () => ({ data: { reporting_currency: "GBP" } })),
}));

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  vi.mocked(getInvestments).mockResolvedValue({ data: REPORT } as never);
  vi.mocked(listInstruments).mockResolvedValue({
    data: [
      { id: "i1", symbol: "VWRL", name: "A world fund", kind: "etf", hidden: false },
      { id: "i2", symbol: "USD", name: "US dollar", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "USD" }] },
      { id: "i5", symbol: "GBP", name: "Pound sterling", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "GBP" }] },
      { id: "i6", symbol: "EUR", name: "Euro", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "EUR" }] },
    ],
  } as never);
});

function renderPage(initialRange?: RangeSearch, initialCurrency?: string) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <InvestmentsPage initialRange={initialRange} initialCurrency={initialCurrency} />
    </QueryClientProvider>,
  );
}

function card(title: string) {
  return screen.getByText(title).closest("[data-slot=card]") as HTMLElement;
}

function rowTexts(element: HTMLElement) {
  return within(element)
    .getAllByRole("row")
    .map((row) => row.textContent);
}

it("test renders holdings grouped by account", async () => {
  renderPage();

  await screen.findByText("VWRL");
  expect(rowTexts(card("Holdings"))).toEqual([
    "HoldingQuantityCostValueSince boughtThis rangeFees",
    "Broker£9,400.00£11,050.00£1,650.00£303.80£4.00",
    "VWRL120£9,400.00£11,050.00£1,650.0017.6%£310.00£4.00",
    "USD cash250-£6.20FX—",
    "Cold wallet£8,000.00*£17,100.00£6,200.00*-£780.00—",
    "BTC0.4£8,000.00£14,200.00£6,200.0077.5%-£900.00—",
    "ETH1.21.2 of unknown costunknown*£2,900.00unknown*£120.00—",
  ]);
  expect(screen.getByText("This range", { selector: "p" }).nextSibling).toHaveTextContent(
    "-£476.20",
  );
  expect(screen.getByText("Since bought", { selector: "p" }).nextSibling).toHaveTextContent(
    "£7,850.00",
  );
});

it("test totals mark the part of known cost", async () => {
  renderPage();

  await screen.findByText("VWRL");
  const figure = (label: string) => screen.getByText(label, { selector: "p" }).nextSibling;
  // Value is all of it; cost and since bought are the known part's, marked.
  expect(figure("Value")).toHaveTextContent(/^£28,150.00$/);
  expect(figure("Cost")).toHaveTextContent(/^£17,400.00\*$/);
  expect(figure("Since bought")).toHaveTextContent(/^£7,850.00\*$/);
  expect(
    screen.getByText(/1 holding has some of its quantity at unknown cost/),
  ).toHaveTextContent(
    "1 holding has some of its quantity at unknown cost. Cost and since bought cover only " +
      "the part of known cost, worth £25,250.00 of the £28,150.00 value.",
  );
});

it("test groups holdings by key when account names repeat", async () => {
  vi.mocked(getInvestments).mockResolvedValue({
    data: {
      ...REPORT,
      holdings: [HOLDING, { ...BTC, account_name: "Broker" }],
      groups: [
        { ...REPORT.groups[0], key: "a1" },
        { ...REPORT.groups[1], key: "a2", name: "Broker" },
      ],
    },
  } as never);
  renderPage();

  await screen.findByText("VWRL");
  const rows = rowTexts(card("Holdings")).map((row) => row?.slice(0, 10));
  expect(rows).toEqual([
    "HoldingQua",
    "Broker£9,4",
    "VWRL120£9,",
    "Broker£8,0",
    "BTC0.4£8,0",
  ]);
});

it("test unknown cost shown as unknown", async () => {
  // A part of unknown cost: known figures for the rest, with a mark.
  const partly = {
    ...BTC,
    quantity: "0.5",
    unknown_quantity: "0.1",
    cost: "8000.00",
    value: "17750.00",
    gain_since_bought: "6200.00",
    gain_since_bought_pct: "77.5",
  };
  vi.mocked(getInvestments).mockResolvedValue({
    data: { ...REPORT, holdings: [partly, ETH], groups: [REPORT.groups[1]] },
  } as never);
  renderPage();

  const btc = within((await screen.findByText("BTC")).closest("tr") as HTMLElement);
  expect(btc.getByText("0.1 of unknown cost")).toBeInTheDocument();
  expect(btc.getAllByText("*")).toHaveLength(2);
  const eth = within(screen.getByText("ETH").closest("tr") as HTMLElement);
  expect(eth.getAllByText("unknown")).toHaveLength(2);
  expect(screen.getByText(/came in at unknown cost/)).toBeInTheDocument();
});

it("test no unknown-cost note when every cost is known", async () => {
  vi.mocked(getInvestments).mockResolvedValue({
    data: {
      ...REPORT,
      holdings: [HOLDING, BTC],
      groups: [REPORT.groups[0], { ...REPORT.groups[1], unknown_cost_count: 0 }],
      total: { ...TOTALS, known_value: TOTALS.value, unknown_cost_count: 0 },
    },
  } as never);
  renderPage();

  await screen.findByText("VWRL");
  expect(screen.queryByText(/unknown cost/)).toBeNull();
  expect(screen.queryByText("*")).toBeNull();
});

it("test group by kind", async () => {
  const user = userEvent.setup();
  renderPage();
  await screen.findByText("VWRL");

  vi.mocked(getInvestments).mockResolvedValue({
    data: {
      ...REPORT,
      group_by: "kind",
      holdings: [BTC, ETH, HOLDING, CASH],
      groups: [
        { ...TOTALS, key: "crypto", name: "crypto" },
        { ...TOTALS, key: "etf", name: "etf" },
        { ...TOTALS, key: "fiat", name: "fiat" },
      ],
    },
  } as never);
  await user.click(screen.getByRole("button", { name: "Kind" }));

  await waitFor(() =>
    expect(getInvestments).toHaveBeenLastCalledWith(
      expect.objectContaining({ query: expect.objectContaining({ group_by: "kind" }) }),
    ),
  );
  expect(await screen.findByText("Crypto")).toBeInTheDocument();
  const rows = rowTexts(card("Holdings")).map((row) => row?.split("£")[0]);
  // Under a kind, each holding says which account it is in.
  expect(rows).toEqual([
    "HoldingQuantityCostValueSince boughtThis rangeFees",
    "Crypto",
    "BTCCold wallet0.4",
    "ETHCold wallet1.21.2 of unknown costunknown*",
    "ETF",
    "VWRLBroker120",
    "Cash",
    "USD cashBroker250-",
  ]);
});

it("test passes currency and range", async () => {
  const user = userEvent.setup();
  renderPage({ preset: "custom", start: "2026-01-01", end: "2026-03-31" }, "USD");

  await waitFor(() =>
    expect(getInvestments).toHaveBeenCalledWith({
      query: { start: "2026-01-01", end: "2026-03-31", currency: "USD", group_by: "account" },
      throwOnError: true,
    }),
  );
  // The link's currency, never the setting's first.
  expect(getInvestments).not.toHaveBeenCalledWith(
    expect.objectContaining({ query: expect.objectContaining({ currency: "GBP" }) }),
  );

  await user.click(screen.getByRole("button", { name: "12 months" }));
  await waitFor(() =>
    expect(getInvestments).toHaveBeenLastCalledWith(
      expect.objectContaining({ query: expect.objectContaining(presetRange("1y")) }),
    ),
  );

  await user.click(screen.getByRole("combobox", { name: "Currency" }));
  await user.click(await screen.findByRole("option", { name: "EUR" }));
  await waitFor(() =>
    expect(getInvestments).toHaveBeenLastCalledWith(
      expect.objectContaining({ query: expect.objectContaining({ currency: "EUR" }) }),
    ),
  );
  expect(localStorage.getItem("lararium.reportCurrency")).toBe("EUR");
});

it("test sales table", async () => {
  // Sold wholly, then half, from quantity of unknown cost.
  const unknown = {
    ...SALE,
    transaction_id: "t2",
    booking_date: "2026-09-12",
    account_name: "Cold wallet",
    symbol: "ETH",
    quantity: "0.3",
    proceeds: "720.00",
    cost: null,
    realised: null,
    fees: "0",
    unknown_share: "1",
  };
  const half = {
    ...unknown,
    transaction_id: "t3",
    booking_date: "2026-09-01",
    cost: "300.00",
    realised: "60.00",
    unknown_share: "0.5",
  };
  vi.mocked(getInvestments).mockResolvedValue({
    data: { ...REPORT, sales: [SALE, unknown, half] },
  } as never);
  renderPage();

  await screen.findByText("Sold in this range");
  expect(rowTexts(card("Sold in this range"))).toEqual([
    "DateHoldingQuantityProceedsCostRealisedFees",
    "2026-10-04VWRL · Broker10£980.00£790.00£190.00£1.00",
    "2026-09-12ETH · Cold wallet0.3£720.00unknown*unknown*—",
    "2026-09-01ETH · Cold wallet0.3£720.00£300.00*£60.00*—",
  ]);
  expect(screen.getByText(/sold from quantity of unknown cost/)).toBeInTheDocument();
});

it("test says when nothing was sold", async () => {
  vi.mocked(getInvestments).mockResolvedValue({ data: { ...REPORT, sales: [] } } as never);
  renderPage();

  expect(await screen.findByText("Nothing sold in these dates")).toBeInTheDocument();
});

it("test warns about holdings missing a price", async () => {
  vi.mocked(getInvestments).mockResolvedValue({
    data: {
      ...REPORT,
      holdings: [
        {
          ...HOLDING,
          value: null,
          gain_since_bought: null,
          gain_since_bought_pct: null,
          range_gain: null,
          status: "missing_price",
        },
      ],
      groups: [REPORT.groups[0]],
      missing_count: 2,
    },
  } as never);
  renderPage();

  expect(
    await screen.findByText(
      "2 items are missing a price or FX rate and are excluded from the totals",
    ),
  ).toBeInTheDocument();
  const row = within(screen.getByText("VWRL").closest("tr") as HTMLElement);
  expect(row.getByText("Missing price")).toBeInTheDocument();
});
