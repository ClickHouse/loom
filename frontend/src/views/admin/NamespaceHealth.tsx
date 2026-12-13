import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Select } from "@clickhouse/click-ui/Select";
import { Table } from "@clickhouse/click-ui/Table";
import {
  EXTRACTION_LIMIT,
  getCalibration,
  getExtractionBatches,
  getMemoryHealth,
  type Calibration,
  type ExtractionBatches,
  type MemoryHealth,
} from "../../api/maintenance";
import { useIdentity } from "../../lib/state";
import { useAbortableEffect } from "../../lib/hooks";
import { AgentBadge } from "../../components/AgentBadge";
import { ListState } from "../../components/ui/ListState";
import { Loading, MetaList, MetaRow, Panel, SectionHeading, Stat } from "../../components/ui";
import { ListTime } from "../../components/ui/ListTime";

// What each calibration tier is, for the caption over the gates.
const CALIBRATION_FROM: Record<string, string> = {
  namespace: "this namespace's calibration",
  cluster: "the cluster's calibration",
  scalar: "the default settings",
};

// The windows the memory report is read over, in days.
const WINDOW_DAYS = [7, 30, 90, 365];

type Read<T> = { value: T } | { error: unknown } | null;

/** One read per section, so a failed one leaves the others on screen. */
function useRead<T>(read: (signal: AbortSignal) => Promise<T>, deps: unknown[]): [Read<T>, () => void] {
  const [state, setState] = useState<Read<T>>(null);
  const [reload, setReload] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      setState(null);
      read(signal)
        .then((value) => live() && setState({ value }))
        .catch((error) => live() && setState({ error }));
    },
    [...deps, reload],
  );
  return [state, () => setReload((n) => n + 1)];
}

/**
 * One namespace's own health: how much of what it stores is recalled within the window
 * picked above the report (memory.health), the similarity gates its searches run under
 * (calibration.get), and its newest extraction batches (memory.extraction_status).
 */
export function NamespaceHealthPanel() {
  const identity = useIdentity();
  const deps = [identity.org, identity.namespace];
  const [windowDays, setWindowDays] = useState(30);
  const [health, rereadHealth] = useRead(
    (signal) => getMemoryHealth(identity, { silentAfterDays: windowDays, signal }),
    [...deps, windowDays],
  );
  const [calibration, rereadCalibration] = useRead((signal) => getCalibration(identity, { signal }), deps);
  const [batches, rereadBatches] = useRead((signal) => getExtractionBatches(identity, { signal }), deps);

  return (
    <div className="space-y-6">
      {/* The select sits outside the report's states: it stays usable while a read runs
          and after one failed. */}
      <div className="space-y-3">
        <Select
          label="Window"
          orientation="horizontal"
          value={String(windowDays)}
          onSelect={(value) => setWindowDays(Number(value))}
          className="w-56"
        >
          {WINDOW_DAYS.map((days) => (
            <Select.Item key={days} value={String(days)}>
              {days} days
            </Select.Item>
          ))}
        </Select>
        {section(health, "memory report", rereadHealth, (h) => (
          <MemoryReport health={h} />
        ))}
      </div>
      {section(calibration, "search gates", rereadCalibration, (c) => (
        <SearchGates calibration={c} />
      ))}
      {section(batches, "extraction batches", rereadBatches, (b) => (
        <Extractions batches={b} />
      ))}
    </div>
  );
}

function section<T>(read: Read<T>, things: string, retry: () => void, show: (value: T) => React.ReactNode) {
  if (read === null) return <Loading label={`Loading ${things}`} />;
  if ("error" in read) return <ListState kind="error" things={things} error={read.error} onRetry={retry} />;
  return show(read.value);
}

function MemoryReport({ health }: { health: MemoryHealth }) {
  // A share of the live rows, not of the silent ones; an empty namespace has none to divide by.
  const olderShare = health.live > 0 ? Math.round((health.silent_older / health.live) * 100) : 0;
  return (
    <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-5 gap-3">
      <Stat label="Live memories" value={health.live.toLocaleString()} />
      <Stat label="Ever recalled" value={health.recalled_ever.toLocaleString()} />
      <Stat
        label="Silent"
        value={`${Math.round(health.silent_share * 100)}%`}
        hint={`not recalled in ${health.silent_after_days} days`}
      />
      <Stat
        label="Silent the whole window"
        value={health.silent_older.toLocaleString()}
        hint={`${olderShare}% of live · older than ${health.silent_after_days} days and not recalled in them`}
      />
      <Stat label="Expiring in 7 days" value={health.staleness.expiring_7d.toLocaleString()} />
      <NativeShare health={health} />
    </div>
  );
}

/** The share of the coding agents' saves that went to the client's native memory rather
 *  than to Loom, over the sessions that counted both. */
function NativeShare({ health }: { health: MemoryHealth }) {
  const counted = health.store_writes;
  const share = counted?.native_share;
  return (
    <Stat
      label="Share of agent saves to Claude Code auto memory or Codex memories"
      value={share == null ? "no data" : `${Math.round(share * 100)}%`}
      hint={
        counted
          ? `${counted.sessions.toLocaleString()} coding ${counted.sessions === 1 ? "session" : "sessions"}`
          : undefined
      }
    />
  );
}

function SearchGates({ calibration }: { calibration: Calibration }) {
  const from = CALIBRATION_FROM[calibration.source] ?? `the ${calibration.source} calibration`;
  return (
    <Panel>
      <SectionHeading label="Search gates" level={2} caption={`From ${from}.`} />
      <MetaList className="mt-2">
        <MetaRow label="Embedder" mono>
          {calibration.embedder_model || "—"}
        </MetaRow>
        <MetaRow label="Noise floor">{calibration.noise_floor.toFixed(3)}</MetaRow>
        <MetaRow label="Abstain below">{calibration.abstain_threshold.toFixed(3)}</MetaRow>
        <MetaRow label="Conflict above">{calibration.conflict_threshold.toFixed(3)}</MetaRow>
        <MetaRow label="Duplicate above">{calibration.duplicate_threshold.toFixed(3)}</MetaRow>
      </MetaList>
    </Panel>
  );
}

function Extractions({ batches }: { batches: ExtractionBatches }) {
  return (
    <section>
      <SectionHeading
        label="Recent extractions"
        level={2}
        caption={`${batchCount(batches.batches.length)}: ${batches.pending} waiting, ${batches.failed} failed`}
      />
      {batches.batches.length === 0 ? (
        <p className="text-sm text-text-muted">No transcript was queued for extraction.</p>
      ) : (
        <Table
          aria-label="Recent extractions"
          size="sm"
          headers={[
            { label: "Agent" },
            { label: "Status", width: "120px" },
            { label: "Messages", width: "100px" },
            { label: "Written", width: "90px" },
            { label: "Queued", width: "110px" },
          ]}
          rows={batches.batches.map((b) => ({
            id: b.queue_id,
            items: [
              { label: <AgentBadge agent={b.agent} /> },
              {
                label: (
                  <Badge
                    text={b.status}
                    state={b.status === "failed" ? "danger" : b.status === "done" ? "success" : "neutral"}
                    size="sm"
                  />
                ),
              },
              { label: <span className="tabular">{b.message_count}</span> },
              { label: <span className="tabular">{b.written}</span> },
              { label: b.enqueued_at ? <ListTime time={b.enqueued_at} quiet /> : "—" },
            ],
          }))}
        />
      )}
    </section>
  );
}

function batchCount(n: number): string {
  if (n === EXTRACTION_LIMIT) return `The newest ${n}`;
  return n === 1 ? "1 batch" : `${n} batches`;
}
