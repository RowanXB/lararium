import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import { getFinanceSettings, getHoldings, listAccounts, listInstruments } from "../api";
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

function renderPage(client = new QueryClient()) {
  render(
    <QueryClientProvider client={client}>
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

function pick(control: "Group by" | "Then by", name: string) {
  return userEvent.click(
    within(screen.getByRole("group", { name: control })).getByRole("button", { name }),
  );
}

it("test held and owed follow the parts shown", async () => {
  renderPage();
  await screen.findByText("ETFs");
  expect(screen.queryByText("Owed")).toBeNull();

  await pick("Then by", "Account");

  // The card is a part of Cash now: what is owed shows though Cash nets above zero.
  expect(screen.getByText("Held").nextSibling).toHaveTextContent("£8,000.00");
  expect(screen.getByText("Owed").nextSibling).toHaveTextContent("£500.00");
});

it("test a group netting to zero keeps its parts and takes no share", async () => {
  vi.mocked(getHoldings).mockResolvedValue({
    data: [HOLDINGS[0], { ...HOLDINGS[2], value: "-2000.00" }, HOLDINGS[1]],
  } as never);
  renderPage();
  await screen.findByText("ETFs");

  await pick("Then by", "Account");

  expect(rows()).toEqual([
    "ETFs£6,000.00100%BrokerVWRL£6,000.00100%",
    "Cash£0.00BankGBP£2,000.00100%CardGBP-£2,000.00",
  ]);
});

it("test a day's holdings are grouped by the accounts read with them", async () => {
  renderPage();
  await screen.findByText("ETFs");
  await pick("Group by", "Institution");
  expect(rows()).toEqual(["BrokerageVWRL£6,000.0080%", "NorthbankGBP£1,500.0020%"]);

  // A sync adds a pot at Northbank; the next day read has it, and the account list with it.
  const pot = { ...HOLDINGS[0], account_id: "a5", account_name: "Pot", value: "500.00" };
  vi.mocked(getHoldings).mockResolvedValue({ data: [...HOLDINGS, pot] } as never);
  const listed = (await vi.mocked(listAccounts).mock.results[0].value).data;
  vi.mocked(listAccounts).mockResolvedValue({
    data: [...listed, { id: "a5", institution_entity_id: "e1", institution_name: "Northbank" }],
  } as never);
  fireEvent.change(screen.getByLabelText("On"), { target: { value: "2026-11-30" } });

  await waitFor(() =>
    expect(rows()).toEqual(["BrokerageVWRL£6,000.0075%", "NorthbankGBP£2,000.0025%"]),
  );
});

it("test what refreshes the holdings after a write refreshes the page", async () => {
  const client = new QueryClient();
  renderPage(client);
  await screen.findByRole("status");

  // A price is saved for BTC: the Prices page refreshes every ["holdings"] query.
  const priced = { ...HOLDINGS[3], unit_price: "900.00", value: "900.00", status: "ok" };
  vi.mocked(getHoldings).mockResolvedValue({ data: [...HOLDINGS.slice(0, 3), priced] } as never);
  await client.invalidateQueries({ queryKey: ["holdings"] });

  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  expect(screen.getByText("Net worth").nextSibling).toHaveTextContent("£8,400.00");
});

it("test waiting for the list of currencies is still loading", async () => {
  vi.mocked(listInstruments).mockReturnValue(new Promise(() => {}) as never);
  renderPage();
  await waitFor(() => expect(getFinanceSettings).toHaveBeenCalled());
  await new Promise((resolve) => setTimeout(resolve, 20));

  expect(screen.getByText("Loading…")).toBeInTheDocument();
  expect(screen.queryByText("No data yet")).toBeNull();
  expect(getHoldings).not.toHaveBeenCalled();
});

it("test a write during the first load is read after it", async () => {
  // The holdings come back missing BTC's price; the accounts are still on their way.
  let sendAccounts: (value: unknown) => void = () => {};
  const listed = (await listAccounts()).data;
  vi.mocked(listAccounts).mockReturnValueOnce(
    new Promise((resolve) => (sendAccounts = resolve)) as never,
  );
  const client = new QueryClient();
  renderPage(client);
  await waitFor(() => expect(listAccounts).toHaveBeenCalledTimes(2));

  // A price is saved for BTC and the holdings refreshed, before the accounts arrive.
  const priced = { ...HOLDINGS[3], unit_price: "250.00", value: "250.00", status: "ok" };
  vi.mocked(getHoldings).mockResolvedValue({ data: [...HOLDINGS.slice(0, 3), priced] } as never);
  await client.invalidateQueries({ queryKey: ["holdings"] });
  sendAccounts({ data: listed });

  await waitFor(() =>
    expect(screen.getByText("Net worth").nextSibling).toHaveTextContent("£7,750.00"),
  );
  expect(screen.queryByRole("status")).toBeNull();
});

it("test with a currency known, a failed setting does not stop the page loading", async () => {
  localStorage.setItem("lararium.reportCurrency", "GBP");
  vi.mocked(getFinanceSettings).mockRejectedValueOnce(new Error("down"));
  vi.mocked(getHoldings).mockReturnValue(new Promise(() => {}) as never);
  renderPage(new QueryClient({ defaultOptions: { queries: { retry: false } } }));

  await waitFor(() => expect(getHoldings).toHaveBeenCalled());
  await waitFor(() => expect(screen.getByText(/down/)).toBeInTheDocument());

  expect(screen.getByText("Loading…")).toBeInTheDocument();
  expect(screen.queryByText("No data yet")).toBeNull();
});
