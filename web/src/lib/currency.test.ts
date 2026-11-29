import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import { getFinanceSettings, listInstruments } from "../api";
import {
  allInstrumentsQuery,
  readCurrencySearch,
  REPORT_CURRENCY_KEY,
  useReportCurrency,
} from "./currency";

const navigate = vi.fn();

vi.mock("@tanstack/react-router", () => ({ useNavigate: () => navigate }));
vi.mock("../api", () => ({
  getFinanceSettings: vi.fn(async () => ({ data: { reporting_currency: "GBP" } })),
  // The ledger's currencies, one hidden; the symbol is free text, the code is ISO 4217's.
  listInstruments: vi.fn(async () => ({
    data: [
      ["GBP", "£", false],
      ["USD", "US$", false],
      ["EUR", "€", true],
    ].map(([code, symbol, hidden]) => ({
      id: code,
      symbol,
      name: code,
      kind: "fiat",
      hidden,
      identifiers: [{ scheme: "iso4217", value: code }],
    })),
  })),
}));

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
});

function render(initial?: string, client = new QueryClient()) {
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client }, children);
  return renderHook((link: string | undefined) => useReportCurrency(link), {
    wrapper,
    initialProps: initial,
  });
}

it("reads the search param, else the setting", () => {
  expect(readCurrencySearch({ currency: "USD" })).toEqual({ currency: "USD" });
  // Only what can be an ISO 4217 code is kept.
  expect(readCurrencySearch({ currency: "usd" })).toEqual({ currency: undefined });
  expect(readCurrencySearch({ currency: 5 })).toEqual({ currency: undefined });
  expect(readCurrencySearch({})).toEqual({ currency: undefined });
});

it("takes the search param over the stored pick", async () => {
  localStorage.setItem(REPORT_CURRENCY_KEY, "EUR");
  const { result } = render("USD");
  await waitFor(() => expect(result.current[0]).toBe("USD"));
});

it("stores a currency a link brings, so the other tabs open in it too", async () => {
  localStorage.setItem(REPORT_CURRENCY_KEY, "EUR");
  render("USD");
  await waitFor(() => expect(localStorage.getItem(REPORT_CURRENCY_KEY)).toBe("USD"));
  // The link's URL already says it.
  expect(navigate).not.toHaveBeenCalled();
});

it("follows the search param when it changes", async () => {
  const { result, rerender } = render("USD");
  await waitFor(() => expect(result.current[0]).toBe("USD"));
  rerender("EUR");
  expect(result.current[0]).toBe("EUR");
});

it("neither uses nor stores a code that is no currency of the ledger", async () => {
  localStorage.setItem(REPORT_CURRENCY_KEY, "USD");
  const { result } = render("XYZ");
  await waitFor(() => expect(result.current[0]).toBe("USD"));
  expect(localStorage.getItem(REPORT_CURRENCY_KEY)).toBe("USD");
});

it("falls back to the setting from a stored code that is no currency any more", async () => {
  localStorage.setItem(REPORT_CURRENCY_KEY, "XYZ");
  const { result } = render();
  await waitFor(() => expect(result.current[0]).toBe("GBP"));
});

it("leaves the stored pick alone without a link's currency", () => {
  localStorage.setItem(REPORT_CURRENCY_KEY, "EUR");
  render();
  expect(localStorage.getItem(REPORT_CURRENCY_KEY)).toBe("EUR");
});

it("takes the stored pick over the setting", async () => {
  localStorage.setItem(REPORT_CURRENCY_KEY, "EUR");
  const { result } = render();
  await waitFor(() => expect(result.current[0]).toBe("EUR"));
  // The setting arriving changes nothing.
  await waitFor(() => expect(getFinanceSettings).toHaveBeenCalled());
  expect(result.current[0]).toBe("EUR");
});

it("falls back to the setting", async () => {
  const { result } = render();
  await waitFor(() => expect(result.current[0]).toBe("GBP"));
});

it("keeps a checked currency when refreshing the list of currencies fails", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { result } = render("USD", client);
  await waitFor(() => expect(result.current[0]).toBe("USD"));

  vi.mocked(listInstruments).mockRejectedValueOnce(new Error("offline"));
  await act(() => client.refetchQueries({ queryKey: allInstrumentsQuery.queryKey }));

  expect(client.getQueryState(allInstrumentsQuery.queryKey)?.status).toBe("error");
  // The hook has seen the failure (React Query notifies its observers in a later tick).
  await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
  expect(result.current[0]).toBe("USD");
});

it("writes a pick to storage and to the search params, never the setting", async () => {
  const { result } = render();
  await waitFor(() => expect(result.current[0]).toBe("GBP"));

  act(() => result.current[1]("USD"));

  expect(result.current[0]).toBe("USD");
  expect(localStorage.getItem(REPORT_CURRENCY_KEY)).toBe("USD");
  expect(navigate).toHaveBeenCalledTimes(1);
  const options = navigate.mock.calls[0][0] as {
    replace: boolean;
    search: (prev: Record<string, unknown>) => Record<string, unknown>;
  };
  expect(options.replace).toBe(true);
  // The range already in the URL stays.
  expect(options.search({ preset: "1y" })).toEqual({ preset: "1y", currency: "USD" });
});
