import { Table } from "@clickhouse/click-ui/Table";
import type { CostRow } from "../../api";
import { usd } from "../../lib/usd";
import { OrgSpend } from "./OrgSpend";

/** The ledger operation the decision mining worker books each document's model calls to. */
export const MINING_OPERATION = "worker.decision_mining";

/** One source's spend, or the org's (`id` null) for the All sources row. `runs` counts the
 *  worker's ledger rows: one per run on a document that spent, not its model calls. */
export interface SpendRow {
  id: string | null;
  label: string;
  today: number;
  week: number;
  runs: number;
}

/** The rows of the table from the summary's rows, grouped by source and day: the All
 *  sources row first, then each source, the costliest over the week first. A source the
 *  registry no longer names reads "Removed source". */
export function spendRows(rows: CostRow[], today: string): SpendRow[] {
  const total: SpendRow = { id: null, label: "All sources", today: 0, week: 0, runs: 0 };
  const bySource = new Map<string, SpendRow>();
  for (const r of rows) {
    const id = r.source ?? "";
    let row = bySource.get(id);
    if (!row) {
      row = { id, label: r.source_name || "Removed source", today: 0, week: 0, runs: 0 };
      bySource.set(id, row);
    }
    for (const into of [row, total]) {
      into.week += r.cost_usd || 0;
      into.runs += r.ops || 0;
      if (r.day === today) into.today += r.cost_usd || 0;
    }
  }
  const sources = [...bySource.values()].sort((a, b) => b.week - a.week || a.label.localeCompare(b.label));
  return [total, ...sources];
}

/**
 * What mining decisions from each of the org's sources cost over the last 7 days, in UTC,
 * from the ledger: one org-wide `cost.summary` read of the decision mining worker's rows,
 * grouped by source and day.
 */
export function DecisionMiningSpendPanel() {
  return (
    <OrgSpend
      operation={MINING_OPERATION}
      groupBy={["source", "day"]}
      things="decision mining spend"
      fold={spendRows}
      table={(rows) => (
        <Table
          aria-label="Decision mining spend"
          size="sm"
          headers={[
            { label: "Source" },
            { label: "Today (UTC)", width: "130px" },
            { label: "Last 7 days (UTC)", width: "150px" },
            { label: "Document runs", width: "130px" },
          ]}
          rows={rows.map((r) => ({
            id: r.id ?? "all",
            items: [
              { label: r.id === null ? <strong>{r.label}</strong> : r.label },
              { label: <span className="tabular">{usd(r.today)}</span> },
              { label: <span className="tabular">{usd(r.week)}</span> },
              { label: <span className="tabular">{r.runs.toLocaleString()}</span> },
            ],
          }))}
        />
      )}
    />
  );
}
