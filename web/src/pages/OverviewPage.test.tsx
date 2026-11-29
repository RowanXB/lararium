import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import {
  getCashFlow,
  getHoldings,
  getNetWorth,
  listAccounts,
  listInstruments,
  listTransfers,
} from "../api";
import { dayBefore } from "../lib/dates";
import { CHART } from "../lib/theme";
import { presetRange } from "../lib/range";
import { OverviewPage } from "./OverviewPage";

const ACCOUNT = { id: "a1", name: "Bank", system: false, excluded_from_reports: false };
const FLOW = {
  start: "2026-11-01",
  end: "2026-11-26",
  bucket: "day",
  income: "2000.00",
  spending: "500.00",
  net: "1500.00",
  missing_count: 0,
  periods: [{ start: "2026-11-01", income: "2000.00", spending: "500.00" }],
  categories: [
    { category: "eating_out", income: "0", spending: "300.00" },
    { category: "salary", income: "400.00", spending: "0" },
    { category: null, income: "1600.00", spending: "200.00" },
  ],
  payees: [{ name: "Corner cafe", spending: "300.00" }],
  hidden_accounts: [],
  reconciliation: {
    moved_in_kind: "0",
    non_trade_coin_fees: "0",
    unexplained: "0",
    not_spending: "0",
  },
};

vi.mock("../api", () => ({
  getNetWorth: vi.fn(),
  getHoldings: vi.fn(),
  getCashFlow: vi.fn(),
  listAccounts: vi.fn(),
  listTransfers: vi.fn(),
  listInstruments: vi.fn(),
  getFinanceSettings: vi.fn(async () => ({ data: { reporting_currency: "GBP" } })),
}));

// A canvas has nothing to draw on in jsdom; what the charts are given is tested beside them.
vi.mock("../components/charts/EChart", () => ({ EChart: () => null }));

const navigate = vi.fn();

type Point = { day: string; value: string; missing_count: number };

// The close before the range is asked for on its own (start and end that day), the range's
// days apart.
function mockNetWorth(opening: Point, series: Point[]) {
  const reply = async ({ query }: { query: { start: string; end: string } }) => ({
    data: query.start === query.end ? [opening] : series,
  });
  vi.mocked(getNetWorth).mockImplementation(reply as never);
}

vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => navigate,
  Link: ({
    children,
    to,
    search,
  }: {
    children: ReactNode;
    to: string;
    search?: Record<string, string>;
  }) => <a href={search ? `${to}?${new URLSearchParams(search)}` : to}>{children}</a>,
}));

beforeEach(() => {
  vi.clearAllMocks();
  mockNetWorth({ day: "2026-11-10", value: "900.00", missing_count: 0 }, [
    { day: "2026-11-11", value: "1500.00", missing_count: 2 },
  ]);
  vi.mocked(getHoldings).mockResolvedValue({
    data: [
      {
        account_id: "a1",
        account_name: "Bank",
        instrument_id: "i1",
        symbol: "GBP",
        quantity: "1500",
        value: "1500.00",
        status: "ok",
      },
    ],
  } as never);
  vi.mocked(getCashFlow).mockResolvedValue({ data: FLOW } as never);
  vi.mocked(listAccounts).mockResolvedValue({ data: [ACCOUNT] } as never);
  vi.mocked(listTransfers).mockResolvedValue({ data: [] } as never);
  vi.mocked(listInstruments).mockResolvedValue({
    data: [
      { id: "i1", symbol: "GBP", name: "Pound sterling", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "GBP" }] },
      { id: "i2", symbol: "USD", name: "US dollar", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "USD" }] },
      { id: "i4", symbol: "EUR", name: "Euro", kind: "fiat", hidden: false,
        identifiers: [{ scheme: "iso4217", value: "EUR" }] },
      { id: "i3", symbol: "VWRL", name: "A world fund", kind: "etf", hidden: false },
    ],
  } as never);
  localStorage.clear();
});

function renderPage(initialCurrency?: string) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <OverviewPage initialCurrency={initialCurrency} />
    </QueryClientProvider>,
  );
}

it("shows net worth, its change, and warns about missing prices", async () => {
  renderPage();

  expect(await screen.findByText("£1,500.00", { selector: "p.text-4xl" })).toBeInTheDocument();
  expect(screen.getByText(/£600\.00 since/)).toBeInTheDocument();
  expect(
    screen.getByText("2 items are missing a price or FX rate and are excluded from net worth"),
  ).toBeInTheDocument();
});

it("warns when earlier days in the chart are incomplete although the latest is not", async () => {
  mockNetWorth({ day: "2026-11-08", value: "900.00", missing_count: 0 }, [
    { day: "2026-11-09", value: "900.00", missing_count: 1 },
    { day: "2026-11-10", value: "900.00", missing_count: 1 },
    { day: "2026-11-11", value: "1500.00", missing_count: 0 },
  ]);
  renderPage();

  expect(
    await screen.findByText(
      "2 earlier days in the chart leave out items missing a price or FX rate (marked in amber)",
    ),
  ).toBeInTheDocument();
});

it("says when the close the change is counted from is incomplete", async () => {
  mockNetWorth({ day: "2026-11-10", value: "900.00", missing_count: 1 }, [
    { day: "2026-11-11", value: "1500.00", missing_count: 0 },
  ]);
  renderPage();

  expect(
    await screen.findByText(
      "The close before the range, which the change is counted from, leaves out items missing a price or FX rate",
    ),
  ).toBeInTheDocument();
  // It is not a day in the chart.
  expect(screen.queryByText(/earlier days? in the chart/)).not.toBeInTheDocument();
});

it("reads the close before the range again with the series", async () => {
  // A day before the range is back-filled, so every close from then on is £1,000 higher: a
  // change of the range's end alone must not count it.
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("button", { name: "Custom" }));
  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-10-01" } });
  fireEvent.change(screen.getByLabelText("to"), { target: { value: "2026-10-31" } });
  expect(await screen.findByText(/£600\.00 since/)).toBeInTheDocument();

  mockNetWorth({ day: "2026-09-30", value: "1900.00", missing_count: 0 }, [
    { day: "2026-11-15", value: "2500.00", missing_count: 0 },
  ]);
  fireEvent.change(screen.getByLabelText("to"), { target: { value: "2026-11-15" } });

  expect(await screen.findByText("£2,500.00", { selector: "p.text-4xl" })).toBeInTheDocument();
  expect(screen.getByText(/£600\.00 since/)).toBeInTheDocument();
});

it("shows income, spending and what is left, by category and payee", async () => {
  renderPage();

  expect(await screen.findByText("£2,000.00")).toBeInTheDocument();
  expect(screen.getByText("£500.00")).toBeInTheDocument();
  expect(screen.getByText("75% of income")).toBeInTheDocument();
  // A category is free text from the source; none is "Uncategorised".
  expect(screen.getByText("Eating out")).toBeInTheDocument();
  // Uncategorised is in both the spending and the income cards.
  expect(screen.getAllByText("Uncategorised")).toHaveLength(2);
  expect(screen.getByText("Corner cafe")).toBeInTheDocument();
});

it("shows where income came from, largest first, with a link to the Income page", async () => {
  renderPage();

  const card = screen.getByText("Where it came from").closest("[data-slot=card]");
  if (!card) throw new Error("the income card is missing");
  // The fixture lists salary before uncategorised income; the bars follow the amounts. The
  // currency loads after the title, so wait for the bars.
  const rows = await within(card as HTMLElement).findAllByRole("listitem");
  expect(rows.map((row) => row.textContent)).toEqual(["Uncategorised£1,600.00", "Salary£400.00"]);
  expect(screen.getByRole("link", { name: "See all income" })).toBeInTheDocument();
});

it("opens the Income page on the same dates", async () => {
  const user = userEvent.setup();
  renderPage();
  const link = () => screen.getByRole("link", { name: "See all income" });
  await user.click(await screen.findByRole("button", { name: "12 months" }));
  expect(new URLSearchParams(link().getAttribute("href")!.split("?")[1]).get("preset")).toBe("1y");

  await user.click(screen.getByRole("button", { name: "Custom" }));
  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-01-01" } });
  fireEvent.change(screen.getByLabelText("to"), { target: { value: "2026-01-31" } });
  const search = new URLSearchParams(link().getAttribute("href")!.split("?")[1]);
  expect([search.get("preset"), search.get("start"), search.get("end")]).toEqual([
    "custom",
    "2026-01-01",
    "2026-01-31",
  ]);
});

it("opens the Spending page on the same dates", async () => {
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("button", { name: "12 months" }));
  const link = screen.getByRole("link", { name: "See all spending" });
  expect(link.getAttribute("href")).toMatch(/^\/spending\?/);
  expect(new URLSearchParams(link.getAttribute("href")!.split("?")[1]).get("preset")).toBe("1y");
});

it("asks for everything over the chosen preset", async () => {
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("button", { name: "12 months" }));

  const range = presetRange("1y");
  await waitFor(() =>
    expect(getCashFlow).toHaveBeenLastCalledWith(
      expect.objectContaining({ query: { ...range, bucket: "month", currency: "GBP" } }),
    ),
  );
  // The range's days, and the close before it on its own (the reconciliation's start), so
  // the longest range is no longer a series than before.
  expect(getNetWorth).toHaveBeenCalledWith(
    expect.objectContaining({ query: { ...range, currency: "GBP" } }),
  );
  const opensOn = dayBefore(range.start);
  expect(getNetWorth).toHaveBeenCalledWith(
    expect.objectContaining({ query: { start: opensOn, end: opensOn, currency: "GBP" } }),
  );
  expect(getHoldings).toHaveBeenLastCalledWith(
    expect.objectContaining({ query: { date: range.end, currency: "GBP" } }),
  );
});

it("takes any two days, and waits until they make a range", async () => {
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByRole("button", { name: "Custom" }));

  fireEvent.change(screen.getByLabelText("to"), { target: { value: "2026-01-31" } });
  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-02-10" } });
  expect(screen.getByText("Pick a start on or before the end, up to today")).toBeInTheDocument();
  expect(getNetWorth).not.toHaveBeenCalledWith(
    expect.objectContaining({ query: expect.objectContaining({ start: "2026-02-10" }) }),
  );

  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-01-01" } });
  await waitFor(() =>
    expect(getCashFlow).toHaveBeenLastCalledWith(
      expect.objectContaining({
        query: { start: "2026-01-01", end: "2026-01-31", bucket: "day", currency: "GBP" },
      }),
    ),
  );
});

it("points at transfers to review and at hidden accounts", async () => {
  vi.mocked(listAccounts).mockResolvedValue({
    data: [ACCOUNT, { ...ACCOUNT, id: "a2", excluded_from_reports: true }],
  } as never);
  vi.mocked(listTransfers).mockResolvedValue({
    data: [{ status: "awaiting", review_reason: null, overdue: true }],
  } as never);
  renderPage();

  expect(await screen.findByRole("link", { name: "1 transfer needs a look" })).toHaveAttribute(
    "href",
    "/transfers",
  );
  expect(
    screen.getByRole("link", { name: "1 account is hidden from these numbers" }),
  ).toHaveAttribute("href", "/accounts");
});

it("leads to adding a first account when there is none", async () => {
  // The ledger's own accounts don't count as the owner's.
  vi.mocked(listAccounts).mockResolvedValue({ data: [{ ...ACCOUNT, system: true }] } as never);
  renderPage();

  expect(await screen.findByRole("link", { name: "Add your first account" })).toHaveAttribute(
    "href",
    "/accounts/new",
  );
});

it("shows a category its refunds took below zero without a share", async () => {
  vi.mocked(getCashFlow).mockResolvedValue({
    data: {
      ...FLOW,
      spending: "20.00",
      net: "1980.00",
      categories: [
        { category: "eating_out", income: "0", spending: "100.00" },
        { category: "shopping", income: "0", spending: "-80.00" },
      ],
    },
  } as never);
  renderPage();

  // Shares are of the categories that spent; a refunded one shows its amount alone.
  expect(await screen.findByText("Shopping")).toBeInTheDocument();
  expect(screen.getByText("100%")).toBeInTheDocument();
  expect(screen.queryByText(/-\d+%/)).not.toBeInTheDocument();
  expect(screen.queryByText("500%")).not.toBeInTheDocument();
});

it("shows money moved to and from hidden accounts, which is in the categories too", async () => {
  vi.mocked(getCashFlow).mockResolvedValue({
    data: {
      ...FLOW,
      spending: "700.00",
      net: "1300.00",
      categories: [
        ...FLOW.categories.slice(0, 2),
        { category: null, income: "1600.00", spending: "400.00" },
      ],
      hidden_accounts: [
        { account_id: "a9", name: "Pension", moved_in: "0", moved_out: "200.00" },
      ],
    },
  } as never);
  renderPage();

  expect(await screen.findByText("Moved to and from hidden accounts")).toBeInTheDocument();
  expect(screen.getByText("Pension")).toBeInTheDocument();
  expect(screen.getByText("Moved in £200.00")).toBeInTheDocument();
  // The move is uncategorised spending, so it is in that category's share.
  expect(screen.getByText("43%")).toBeInTheDocument();
  expect(screen.getByText("57%")).toBeInTheDocument();
});

it("picks USD and refetches", async () => {
  const user = userEvent.setup();
  renderPage();
  await screen.findByText("£2,000.00");

  await user.click(screen.getByRole("combobox", { name: "Currency" }));
  // Only the ledger's currencies are offered, not a fund.
  expect(screen.queryByRole("option", { name: "VWRL" })).toBeNull();
  await user.click(await screen.findByRole("option", { name: "USD" }));

  await waitFor(() =>
    expect(getCashFlow).toHaveBeenLastCalledWith(
      expect.objectContaining({ query: expect.objectContaining({ currency: "USD" }) }),
    ),
  );
  expect(getNetWorth).toHaveBeenLastCalledWith(
    expect.objectContaining({ query: expect.objectContaining({ currency: "USD" }) }),
  );
  expect(getHoldings).toHaveBeenLastCalledWith(
    expect.objectContaining({ query: expect.objectContaining({ currency: "USD" }) }),
  );
  expect(await screen.findByText("US$2,000.00")).toBeInTheDocument();
  expect(localStorage.getItem("lararium.reportCurrency")).toBe("USD");
});

it("opens on the currency it was given", async () => {
  renderPage("EUR");
  await waitFor(() =>
    expect(getCashFlow).toHaveBeenLastCalledWith(
      expect.objectContaining({ query: expect.objectContaining({ currency: "EUR" }) }),
    ),
  );
  expect(getCashFlow).not.toHaveBeenCalledWith(
    expect.objectContaining({ query: expect.objectContaining({ currency: "GBP" }) }),
  );
});

it("opens the Income and Spending pages in the same currency", async () => {
  renderPage("USD");
  const income = await screen.findByRole("link", { name: "See all income" });
  const spending = await screen.findByRole("link", { name: "See all spending" });
  for (const link of [income, spending]) {
    const search = new URLSearchParams(link.getAttribute("href")!.split("?")[1]);
    expect([search.get("preset"), search.get("currency")]).toEqual(["90d", "USD"]);
  }
});

it("shows negative investment bar", async () => {
  vi.mocked(getCashFlow).mockResolvedValue({
    data: {
      ...FLOW,
      income: "1970.00",
      net: "1470.00",
      categories: [
        { category: "investment", income: "-50.00", spending: "0" },
        { category: "salary", income: "400.00", spending: "0" },
        { category: "fx", income: "20.00", spending: "0" },
        { category: null, income: "1600.00", spending: "200.00" },
      ],
    },
  } as never);
  renderPage();

  const card = screen.getByText("Where it came from").closest("[data-slot=card]") as HTMLElement;
  const rows = await within(card).findAllByRole("listitem");
  // A loss goes below the others, however large.
  expect(rows.map((row) => row.textContent)).toEqual([
    "Uncategorised£1,600.00",
    "Salary£400.00",
    "FX gains£20.00",
    "Investment returns-£50.00",
  ]);
  const bar = (row: HTMLElement) => row.querySelector("[style]") as HTMLElement;
  expect(bar(rows[3]).style.backgroundColor).toBe(hexToRgb(CHART.spending));
  expect(bar(rows[2]).style.backgroundColor).toBe(hexToRgb(CHART.income));
});

function hexToRgb(hex: string): string {
  const [r, g, b] = [1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16));
  return `rgb(${r}, ${g}, ${b})`;
}

it("reconciliation line hidden when all zero", async () => {
  renderPage();
  await screen.findByText("£2,000.00");

  expect(screen.queryByText(/Moved in kind/)).toBeNull();
  expect(screen.queryByText(/Coins spent on fees/)).toBeNull();
  expect(screen.queryByText(/Unexplained/)).toBeNull();
  expect(screen.queryByText(/Not counted as spending/)).toBeNull();
});

it("shows the non-zero parts of net worth's change that are not income or spending", async () => {
  vi.mocked(getCashFlow).mockResolvedValue({
    data: {
      ...FLOW,
      reconciliation: {
        moved_in_kind: "250.00",
        non_trade_coin_fees: "0",
        unexplained: "-3.00",
        not_spending: "40.00",
      },
    },
  } as never);
  renderPage();

  const line = await screen.findByText(/Moved in kind/);
  // Each part as it changed net worth: an outflow not counted as spending took money out.
  expect(line).toHaveTextContent(
    "Net worth also changed by: Moved in kind £250.00 · Unexplained -£3.00 · Not counted as spending -£40.00",
  );
  expect(screen.queryByText(/Coins spent on fees/)).toBeNull();
});

it("says how many entries the income and spending leave out", async () => {
  vi.mocked(getCashFlow).mockResolvedValue({ data: { ...FLOW, missing_count: 3 } } as never);
  renderPage();

  expect(
    await screen.findByText(
      "3 entries are left out of income and spending for lack of a price or an FX rate",
    ),
  ).toBeInTheDocument();
});
