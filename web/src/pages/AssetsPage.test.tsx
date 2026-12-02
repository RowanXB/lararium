import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import { getHoldings, listAccounts, listInstruments } from "../api";
import { AssetsPage } from "./AssetsPage";

const BASE = {
  quantity: "1",
  unit_price: "1",
  fx_rate: "1",
  status: "ok",
};
const HOLDINGS = [
  { ...BASE, account_id: "a1", account_name: "Bank", instrument_id: "gbp", symbol: "GBP",
    price_currency_id: "gbp", value: "2000.00" },
  { ...BASE, account_id: "a2", account_name: "Broker", instrument_id: "vwrl", symbol: "VWRL",
    price_currency_id: "usd", value: "6000.00" },
  { ...BASE, account_id: "a3", account_name: "Card", instrument_id: "gbp", symbol: "GBP",
    price_currency_id: "gbp", value: "-500.00" },
  { ...BASE, account_id: "a4", account_name: "Cold wallet", instrument_id: "btc", symbol: "BTC",
    price_currency_id: null, unit_price: null, value: null, status: "missing_price" },
];

vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => vi.fn(),
  Link: ({ children }: { children: React.ReactNode }) => <a href="/prices">{children}</a>,
}));
vi.mock("../components/charts/EChart", () => ({ EChart: () => null }));
vi.mock("../api", () => ({
  getHoldings: vi.fn(),
  listAccounts: vi.fn(),
  listInstruments: vi.fn(),
  getFinanceSettings: vi.fn(async () => ({ data: { reporting_currency: "GBP" } })),
}));

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  vi.mocked(getHoldings).mockResolvedValue({ data: HOLDINGS } as never);
  // Bank and Card are at one institution.
  vi.mocked(listAccounts).mockResolvedValue({
    data: [
      { id: "a1", institution_entity_id: "e1", institution_name: "Northbank" },
      { id: "a2", institution_entity_id: "e2", institution_name: "Brokerage" },
      { id: "a3", institution_entity_id: "e1", institution_name: "Northbank" },
      { id: "a4", institution_entity_id: null, institution_name: null },
    ],
  } as never);
  vi.mocked(listInstruments).mockResolvedValue({
    data: [
      { id: "gbp", symbol: "GBP", name: "Pound sterling", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "GBP" }] },
      { id: "usd", symbol: "USD", name: "US dollar", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "USD" }] },
      { id: "vwrl", symbol: "VWRL", name: "A world fund", kind: "etf", hidden: false,
        identifiers: [] },
      { id: "btc", symbol: "BTC", name: "Bitcoin", kind: "crypto", hidden: false,
        identifiers: [] },
    ],
  } as never);
});

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AssetsPage />
    </QueryClientProvider>,
  );
}

// The top-level rows; a row with parts has its own list inside.
function rows() {
  const list = screen.getByRole("list", { name: "Groups" });
  return within(list)
    .getAllByRole("listitem")
    .filter((item) => item.parentElement === list)
    .map((item) => item.textContent);
}

function parts(group: string) {
  return within(screen.getByRole("list", { name: group }))
    .getAllByRole("listitem")
    .map((item) => item.textContent);
}

it("test shows holdings by asset class with shares of what is held", async () => {
  renderPage();

  await screen.findByText("ETFs");
  // The card's -£500 nets into Cash: by class, nothing is owed.
  expect(rows()).toEqual(["ETFsVWRL£6,000.0080%", "CashGBP£1,500.0020%"]);
  expect(screen.queryByText("Owed")).toBeNull();
  expect(screen.getByText("Net worth").nextSibling).toHaveTextContent("£7,500.00");
  expect(vi.mocked(getHoldings).mock.calls[0][0]?.query?.currency).toBe("GBP");
});

it("test by account a group below zero is owed and has no share", async () => {
  renderPage();
  await screen.findByText("ETFs");

  await userEvent.click(
    within(screen.getByRole("group", { name: "Group by" })).getByRole("button", {
      name: "Account",
    }),
  );

  expect(rows()).toEqual([
    "BrokerVWRL£6,000.0075%",
    "BankGBP£2,000.0025%",
    "CardGBP-£500.00",
  ]);
  expect(screen.getByText("Held").nextSibling).toHaveTextContent("£8,000.00");
  expect(screen.getByText("Owed").nextSibling).toHaveTextContent("£500.00");
});

it("test by currency an asset counts in its price's currency", async () => {
  renderPage();
  await screen.findByText("ETFs");

  await userEvent.click(
    within(screen.getByRole("group", { name: "Group by" })).getByRole("button", {
      name: "Currency",
    }),
  );

  expect(rows()).toEqual(["USDVWRL£6,000.0080%", "GBPGBP£1,500.0020%"]);
});

it("test names the holdings left out for lack of a price", async () => {
  renderPage();

  expect(await screen.findByRole("status")).toHaveTextContent(
    "1 holding is left out for lack of a price or an FX rate: BTC in Cold wallet (no price)",
  );
});

it("test then by splits each group into parts with shares of the group", async () => {
  renderPage();
  await screen.findByText("ETFs");

  await userEvent.click(within(screen.getByRole("group", { name: "Then by" })).getByRole(
    "button",
    { name: "Institution" },
  ));

  expect(parts("Cash")).toEqual(["NorthbankGBP£1,500.00100%"]);
  expect(parts("ETFs")).toEqual(["BrokerageVWRL£6,000.00100%"]);

  await userEvent.click(within(screen.getByRole("group", { name: "Then by" })).getByRole(
    "button",
    { name: "Account" },
  ));

  expect(parts("Cash")).toEqual(["BankGBP£2,000.00100%", "CardGBP-£500.00"]);
});

it("test picking the second dimension as the first clears the second", async () => {
  renderPage();
  await screen.findByText("ETFs");
  const thenBy = () => within(screen.getByRole("group", { name: "Then by" }));
  await userEvent.click(thenBy().getByRole("button", { name: "Account" }));

  await userEvent.click(
    within(screen.getByRole("group", { name: "Group by" })).getByRole("button", {
      name: "Account",
    }),
  );

  expect(thenBy().getByRole("button", { name: "Nothing" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  expect(thenBy().queryByRole("button", { name: "Account" })).toBeNull();
  expect(rows()[0]).toBe("BrokerVWRL£6,000.0075%");
});
