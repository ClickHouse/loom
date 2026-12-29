import { useState } from "react";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Table } from "@clickhouse/click-ui/Table";
import { getExposureSummary, type ExposureRow, type ExposureSummary } from "../../api";
import { useIdentity } from "../../lib/state";
import { useAbortableEffect } from "../../lib/hooks";
import { AgentBadge, NameBadge } from "../../components/AgentBadge";
import { focusInMain, ListState } from "../../components/ui/ListState";
import { utcTime } from "../../lib/format";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { TableSkeleton } from "../../components/Skeleton";
import { OwnerReportSection } from "./OwnerReport";

const WINDOWS = [
  { value: "24", label: "24 hours" },
  { value: "168", label: "7 days" },
  { value: "720", label: "30 days" },
];

const HEADERS = [
  { label: "Reader" },
  { label: "Agent" },
  { label: "Distinct keys", width: "130px" },
  { label: "Vs. current size", width: "130px" },
  { label: "Reads", width: "90px" },
  { label: "Last read hour (UTC)", width: "140px" },
];

// The count says when the summary may omit some readers.
const LIMIT = 200;

/** Compare historical keys with the live row count. A key can have disappeared
 *  since the read, and the server sends zero when there is no denominator. */
function share({ fraction }: ExposureRow, namespaceRows: number): string {
  if (!namespaceRows) return "No live memories";
  if (fraction > 1) return ">100%";
  if (fraction === 1) return "100%";
  if (fraction > 0 && fraction < 0.005) return "<1%";
  return `${Math.min(99, Math.round(fraction * 100))}%`;
}

/** One row per reader and agent, with historical reads and the current namespace size. */
export function ExposurePanel({ showReads = false }: { showReads?: boolean }) {
  const identity = useIdentity();
  const [hours, setHours] = useState(24);
  const [data, setData] = useState<ExposureSummary | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setData(null);
      getExposureSummary(identity, hours, LIMIT, { signal })
        .then((d) => live() && setData(d))
        .catch((e) => live() && setError(e));
    },
    [identity.org, identity.namespace, hours, reload],
  );

  return (
    <>
      <ListToolbar label="Time window" search={false}>
        <ButtonGroup
          aria-label="Time window"
          options={WINDOWS}
          selected={String(hours)}
          onClick={(v) => setHours(Number(v))}
        />
      </ListToolbar>
      <div role="status" className="text-sm tabular text-text-muted">
        {data && <p className="m-0 mb-2">{rowCount(data)}</p>}
      </div>
      {!!error && <ListState kind="error" things="reads" error={error} onRetry={() => setReload((n) => n + 1)} />}
      {!error && data?.rows.length === 0 && (
        <ListState
          kind="empty"
          icon="eye"
          title="No recorded reads in this window"
          description="Only recorded reads that returned memories appear here. For a recent read, wait a minute and refresh the summary. You can also try a longer window or check whether the exposure ledger is enabled."
          action={{
            label: "Refresh summary",
            type: "secondary",
            onClick: () => {
              focusInMain(null);
              setReload((n) => n + 1);
            },
          }}
        />
      )}
      {!error && data && data.rows.length > 0 && (
        <div className="mb-3 space-y-1 text-sm text-text-muted">
          <p className="m-0">
            Each row pairs a reader with an agent. Reading the same key twice counts as one key and two reads.
            {showReads && " To check individual keys, open Reads and filter by namespace and reader."}
          </p>
          <p className="m-0">
            The percentage compares keys read with the current number of live memories. It can exceed 100% if keys were
            removed after the read.
          </p>
        </div>
      )}
      {!error && (data === null || data.rows.length > 0) && (
        <Table
          aria-label="Memory reads by reader"
          aria-busy={data === null || undefined}
          noDataMessage={data === null ? <TableSkeleton label="Loading reads" /> : undefined}
          size="sm"
          headers={HEADERS}
          rows={(data?.rows ?? []).map((r) => ({
            id: `${r.actor}/${r.agent}`,
            items: [
              { label: <NameBadge name={r.actor} /> },
              { label: <AgentBadge agent={r.agent} /> },
              { label: <span className="tabular">{r.distinct_keys.toLocaleString()}</span> },
              { label: <span className="tabular">{share(r, data?.namespace_rows ?? 0)}</span> },
              { label: <span className="tabular">{r.calls.toLocaleString()}</span> },
              { label: <span className="tabular">{utcTime(r.last_hour, { day: true })}</span> },
            ],
          }))}
        />
      )}
      <OwnerReportSection />
    </>
  );
}

function rowCount({ rows, namespace_rows }: ExposureSummary): string {
  const count =
    rows.length >= LIMIT ? `Top ${LIMIT} rows by distinct keys` : `${rows.length} row${rows.length === 1 ? "" : "s"}`;
  const memories = namespace_rows === 1 ? "1 memory" : `${namespace_rows.toLocaleString()} memories`;
  return `${count} · ${memories} in this namespace`;
}
