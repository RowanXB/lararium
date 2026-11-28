import { useQuery } from "@tanstack/react-query";

import { listInstruments } from "../api";
import { LabelledSelect } from "./LabelledSelect";

type Props = { value: string | undefined; onChange: (code: string) => void };

// The currency a report is in: any of the ledger's visible currencies.
export function CurrencyPicker({ value, onChange }: Props) {
  const instruments = useQuery({
    queryKey: ["instruments", { includeHidden: false }],
    queryFn: async () => (await listInstruments({ throwOnError: true })).data,
  });
  const codes = (instruments.data ?? []).filter((i) => i.kind === "fiat").map((i) => i.symbol);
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
