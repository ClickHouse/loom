import { useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Table } from "@clickhouse/click-ui/Table";
import { listCostRollup, type CostRow } from "../../api";
import { useIdentity } from "../../lib/state";
import { useAbortableEffect } from "../../lib/hooks";
import { usd } from "../../lib/usd";
import { TableSkeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { ScopeBadge } from "../../components/ScopeBadge";

/** The ledger operation the decision mining worker books each document's model calls to. */
export const MINING_OPERATION = "worker.decision_mining";
/** The days the section sums, today (UTC) included. */
const DAYS = 7;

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

/** Today's date in UTC, as the summary's days are. */
const utcToday = () => new Date().toISOString().slice(0, 10);

/**
 * What mining decisions from each of the org's sources cost over the last 7 days, in UTC,
 * from the ledger: one org-wide `cost.summary` read of the decision mining worker's rows,
 * grouped by source and day.
 */
export function DecisionMiningSpendPanel() {
  const identity = useIdentity();
  const [read, setRead] = useState<{ rows: SpendRow[] } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      setRead(null);
      setError(null);
      const today = utcToday();
      listCostRollup(
        { org: identity.org, namespace: identity.namespace },
        { orgWide: true, days: DAYS, operation: MINING_OPERATION, groupBy: ["source", "day"], signal },
      )
        .then((r) => {
          if (live()) setRead({ rows: r.rows.length ? spendRows(r.rows, today) : [] });
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity.org, reload],
  );

  if (error) {
    return (
      <ListState kind="error" things="decision mining spend" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  }
  if (read === null) return <TableSkeleton label="Loading decision mining spend" rows={3} />;
  const scope = <ScopeBadge kind="org" value={identity.org} />;
  if (read.rows.length === 0)
    return (
      <div className="flex flex-wrap items-center gap-2 text-sm text-text-muted">
        {scope}
        <Icon name="check-in-circle" size="sm" color="var(--color-success)" aria-hidden="true" />
        <span>No decision mining spend in the last 7 days.</span>
      </div>
    );
  return (
    <div>
      <div className="mb-3">{scope}</div>
      <Table
        aria-label="Decision mining spend"
        size="sm"
        headers={[
          { label: "Source" },
          { label: "Today (UTC)", width: "130px" },
          { label: "Last 7 days (UTC)", width: "150px" },
          { label: "Document runs", width: "130px" },
        ]}
        rows={read.rows.map((r) => ({
          id: r.id ?? "all",
          items: [
            { label: r.id === null ? <strong>{r.label}</strong> : r.label },
            { label: <span className="tabular">{usd(r.today)}</span> },
            { label: <span className="tabular">{usd(r.week)}</span> },
            { label: <span className="tabular">{r.runs.toLocaleString()}</span> },
          ],
        }))}
      />
    </div>
  );
}
