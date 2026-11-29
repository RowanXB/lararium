import { queryOptions, useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useCallback, useEffect, useMemo, useState } from "react";

import { getFinanceSettings, type InstrumentOut, listInstruments } from "../api";

// The owner's last pick, kept in this browser only: it never writes the setting.
export const REPORT_CURRENCY_KEY = "lararium.reportCurrency";

export const financeSettingsQuery = queryOptions({
  queryKey: ["finance-settings"],
  queryFn: async () => (await getFinanceSettings({ throwOnError: true })).data,
});

// Every instrument, hidden ones too: the API reports in a hidden currency as well.
export const allInstrumentsQuery = queryOptions({
  queryKey: ["instruments", { includeHidden: true }],
  queryFn: async () =>
    (await listInstruments({ query: { include_hidden: true }, throwOnError: true })).data,
});

// A currency's ISO 4217 code, which the API looks it up by (its symbol is free text).
export function currencyCode(instrument: InstrumentOut): string | undefined {
  if (instrument.kind !== "fiat") return undefined;
  return instrument.identifiers.find((i) => i.scheme === "iso4217")?.value;
}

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

// The currency a report page shows: a pick made on the page until the search params change,
// else theirs (`initial`), else the owner's last pick in this browser, else the setting; only
// a code of one of the ledger's currencies, and undefined until those currencies load.
// A pick is kept in the browser and in the search params, so a link opens in it too; a link's
// known currency is kept in the browser as a pick is, so the other report tabs open in it.
export function useReportCurrency(
  initial?: string,
): [code: string | undefined, set: (code: string) => void] {
  const navigate = useNavigate();
  const [picked, setPicked] = useState<string>();
  const [link, setLink] = useState(initial);
  if (link !== initial) {
    setLink(initial);
    setPicked(undefined);
  }
  const settings = useQuery(financeSettingsQuery);
  const instruments = useQuery(allInstrumentsQuery);
  const known = useMemo(
    () => instruments.data && new Set(instruments.data.map(currencyCode)),
    [instruments.data],
  );
  const usable = (code: string | undefined) => (code && known?.has(code) ? code : undefined);
  const linked = usable(initial);

  useEffect(() => {
    if (linked && linked !== stored()) store(linked);
  }, [linked]);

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

  // Without the list of currencies, the setting: a code it cannot check is not used. A list
  // already loaded still checks codes when refreshing it fails.
  const setting = settings.data?.reporting_currency;
  if (!known && instruments.isError) return [setting, set];
  return [known && (usable(picked) ?? linked ?? usable(stored()) ?? setting), set];
}
