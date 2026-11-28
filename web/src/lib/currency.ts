import { queryOptions, useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useCallback, useEffect, useState } from "react";

import { getFinanceSettings } from "../api";

// The owner's last pick, kept in this browser only: it never writes the setting.
export const REPORT_CURRENCY_KEY = "lararium.reportCurrency";

export const financeSettingsQuery = queryOptions({
  queryKey: ["finance-settings"],
  queryFn: async () => (await getFinanceSettings({ throwOnError: true })).data,
});

// The currency a link carries to the page it opens, as a search param.
export type CurrencySearch = { currency?: string };

// A route's validateSearch: keeps only what can be an ISO 4217 code.
export function readCurrencySearch(search: Record<string, unknown>): CurrencySearch {
  const code = search.currency;
  return { currency: typeof code === "string" && /^[A-Z]{3}$/.test(code) ? code : undefined };
}

function stored(): string | undefined {
  // Storage can be blocked (a private window); the page then works without it.
  try {
    return localStorage.getItem(REPORT_CURRENCY_KEY) ?? undefined;
  } catch {
    return undefined;
  }
}

function store(code: string) {
  try {
    localStorage.setItem(REPORT_CURRENCY_KEY, code);
  } catch {
    // Blocked storage: the pick lasts as long as the page and its URL.
  }
}

// The currency a report page shows: the link's (`initial`, from the search params), else the
// owner's last pick in this browser, else the setting; undefined until the setting loads.
// A pick is kept in the browser and in the search params, so a link opens in it too; a link's
// currency is kept in the browser as a pick is, so the other report tabs open in it.
export function useReportCurrency(
  initial?: string,
): [code: string | undefined, set: (code: string) => void] {
  const navigate = useNavigate();
  const [picked, setPicked] = useState(() => initial ?? stored());
  const settings = useQuery(financeSettingsQuery);

  useEffect(() => {
    if (initial && initial !== stored()) store(initial);
  }, [initial]);

  const set = useCallback(
    (code: string) => {
      setPicked(code);
      store(code);
      void navigate({
        to: ".",
        search: (prev: Record<string, unknown>) => ({ ...prev, currency: code }),
        replace: true,
      });
    },
    [navigate],
  );

  return [picked ?? settings.data?.reporting_currency, set];
}
