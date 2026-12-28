import { Table } from "@clickhouse/click-ui/Table";
import type { CostRow } from "../../api";
import { usd } from "../../lib/usd";
import { utcDay } from "../../lib/format";
import { TipTarget } from "../../components/ui/TipTarget";
import { OrgSpend } from "./OrgSpend";

/** The ledger operation the re-derivation worker books each model call to. */
export const REDERIVE_OPERATION = "worker.decision_rederive";

/** One source's spend for one removal, or the org's (`source` null) for the All sources row. */
export interface RederiveRow {
  source: string | null;
  label: string;
  removal: string;
  // The UTC day of the removal's first re-derivation call in the window.
  first: string;
  spend: number;
  calls: number;
}

/** The rows of the table from the summary's rows, grouped by source, removal and day: the
 *  All sources row first, then one row for each source and removal, the costliest first.
 *  A source the registry no longer names reads "Removed source". */
export function rederiveRows(rows: CostRow[]): RederiveRow[] {
  const total: RederiveRow = { source: null, label: "All sources", removal: "", first: "", spend: 0, calls: 0 };
  const byPair = new Map<string, RederiveRow>();
  for (const r of rows) {
    const source = r.source ?? "";
    const removal = r.removal ?? "";
    const key = JSON.stringify([source, removal]);
    let row = byPair.get(key);
    if (!row) {
      row = { source, label: r.source_name || "Removed source", removal, first: "", spend: 0, calls: 0 };
      byPair.set(key, row);
    }
    if (r.day && (!row.first || r.day < row.first)) row.first = r.day;
    for (const into of [row, total]) {
      into.spend += r.cost_usd || 0;
      into.calls += r.ops || 0;
    }
  }
  const pairs = [...byPair.values()].sort(
    (a, b) => b.spend - a.spend || a.label.localeCompare(b.label) || a.first.localeCompare(b.first),
  );
  return [total, ...pairs];
}

/** A removal's cell: the day of its first re-derivation call, its id in the tooltip. */
function RemovalCell({ row }: { row: RederiveRow }) {
  if (row.source === null) return null;
  const label = row.first ? `Removal of ${utcDay(row.first)}` : "Removal";
  if (!row.removal) return <span>{label}</span>;
  return (
    <TipTarget tip={`Removal ${row.removal}`} underline>
      {label}
    </TipTarget>
  );
}

/**
 * What stating decisions again from their remaining sources cost after the org's privacy
 * removals, over the last 7 days in UTC, from the ledger: one org-wide `cost.summary`
 * read of the re-derivation worker's rows, grouped by source, removal and day.
 */
export function DecisionRederiveSpendPanel() {
  return (
    <OrgSpend
      operation={REDERIVE_OPERATION}
      groupBy={["source", "removal", "day"]}
      things="re-derivation spend"
      fold={rederiveRows}
      table={(rows) => (
        <Table
          aria-label="Re-derivation spend"
          size="sm"
          headers={[
            { label: "Source" },
            { label: "Removal", width: "190px" },
            { label: "Last 7 days (UTC)", width: "150px" },
            { label: "Calls", width: "90px" },
          ]}
          rows={rows.map((r) => ({
            id: r.source === null ? "all" : JSON.stringify([r.source, r.removal]),
            items: [
              { label: r.source === null ? <strong>{r.label}</strong> : r.label },
              { label: <RemovalCell row={r} /> },
              { label: <span className="tabular">{usd(r.spend)}</span> },
              { label: <span className="tabular">{r.calls.toLocaleString()}</span> },
            ],
          }))}
        />
      )}
    />
  );
}
