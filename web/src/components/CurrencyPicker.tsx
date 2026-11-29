import { useQuery } from "@tanstack/react-query";

import { allInstrumentsQuery, currencyCode } from "../lib/currency";
import { LabelledSelect } from "./LabelledSelect";

type Props = { value: string | undefined; onChange: (code: string) => void };

// The currency a report is in: any of the ledger's visible currencies, by ISO 4217 code.
export function CurrencyPicker({ value, onChange }: Props) {
  const instruments = useQuery(allInstrumentsQuery);
  const codes = (instruments.data ?? [])
    .filter((i) => !i.hidden)
    .flatMap((i) => currencyCode(i) ?? []);
  // The one shown stays listed while the list loads, or if its instrument is hidden.
  if (value && !codes.includes(value)) codes.unshift(value);
  return (
    <LabelledSelect
      label="Currency"
      value={value}
      options={codes.map((code) => ({ value: code, label: code }))}
      onChange={onChange}
    />
  );
}
