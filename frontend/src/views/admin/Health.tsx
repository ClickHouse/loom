import { useState, type ReactNode } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { useStore, useIdentity } from "../../lib/state";
import { hasOrgAdminClaim, hasPlatformAdminClaim } from "../../lib/role";
import {
  CONSOLIDATION_RUNS_LIMIT,
  getJson,
  getMemoryById,
  listConsolidations,
  type ConsolidationRunRow,
  getExtractionQuality,
  type ExtractionQualityRow,
  getOpsHealth,
  type OpsHealthCheck,
  type OpMixData,
} from "../../api";
import { useAbortableEffect } from "../../lib/hooks";
import { isRecord } from "../../lib/guards";
import { Skeleton, TableSkeleton } from "../../components/Skeleton";
import { EmptyState } from "../../components/EmptyState";
import { ListState } from "../../components/ui/ListState";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import * as words from "../../lib/maintenanceWords";
import { ListTime } from "../../components/ui/ListTime";
import { parseChTime } from "../../lib/chTime";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { BusyButton } from "../../components/ui/BusyButton";
import { ScopeBadge } from "../../components/ScopeBadge";
import { PageContainer } from "../../layout/PageContainer";
import {
  Alert,
  LoadingSkeleton,
  MetaList,
  MetaRow,
  PageHeader,
  Stat,
  TabTrigger,
  TextClamp,
} from "../../components/ui";
import { NO_NAMESPACE_PICKED, useNamespaceRoleRead } from "../../lib/namespaceRole";
import { callReason } from "../../lib/callReason";
import { isCollectionName } from "../../lib/namespace";
import { NamespaceHealthPanel } from "./NamespaceHealth";
import { ProjectionFailuresPanel } from "./ProjectionFailures";
import { RepairsPanel } from "./Repairs";
import { AssistantHealthRow } from "./AssistantHealthRow";

// The worker whose row carries what its passes counted (`counts`, `counts_28d`).
const RETIRE_WORKER = "knowledge_source_retire";

// Friendly label + blurb per worker; unknown workers fall through to
// a default rendering (raw name + "background worker").
const WORKER_INFO: Record<string, { label: string; blurb: string }> = {
  embedding_worker: {
    label: "Memory indexing",
    blurb: "Embeds new memories so they show up in search.",
  },
  audit_verifier: {
    label: "Audit integrity",
    blurb: "Hourly tamper-check on the audit log.",
  },
  erasure_recovery: {
    label: "Erasure retry",
    blurb: "Re-runs failed data-erasure requests.",
  },
  entity_extractor: {
    label: "Entity extraction",
    blurb: "Tags people/places/things on new memories.",
  },
  dedup_worker: {
    label: "Memory dedup",
    blurb: "Merges semantically-near-duplicate memories.",
  },
  conflicts_worker: {
    label: "Conflict detection",
    blurb: "Flags memories that disagree with each other.",
  },
  knowledge_source_requests: {
    label: "Sync requests",
    blurb: "Starts a source's sync when someone asks for it.",
  },
  copy_rule_runs: {
    label: "Copy rule schedules",
    blurb: "Runs each scheduled copy rule when it is due.",
  },
  [RETIRE_WORKER]: {
    label: "Source copy retirement",
    blurb: "Removes the copies of removed sources and of sources nobody verified.",
  },
};

interface WorkerRow {
  name: string;
  effective: boolean;
  disabled_reason?: string;
  interval_seconds?: number;
  // The wait after a pass that found no work, when the worker has one.
  idle_interval_seconds?: number;
  // How long one pass may run before it reports again.
  max_pass_seconds?: number;
  // last_run_at: latest tick regardless of outcome (success iff
  // consecutive_failures==0); last_error: set only on a failed tick.
  last_run_at?: string;
  last_duration_ms?: number;
  consecutive_failures?: number;
  total_runs?: number;
  last_error?: string;
  // The store's contribution. Under blue/green this process (the web tier) runs no
  // worker; the backend merges the freshest loom.worker_status row per worker in, and
  // says where it came from.
  last_pass_status?: PassStatus;
  reporting_from?: string;
  rows_written?: number;
  // The last namespace the pass reached ('' for workers with no notion of one) and why it
  // ran ("manual" = an operator ran it).
  namespace?: string;
  trigger?: string;
  // What the newest stored pass counted, and the reading of the passes of 28 days; each
  // absent when the server sent none.
  counts?: Record<string, number>;
  counts_28d?: Record<string, number>;
  // When the oldest pass of that reading started.
  first_pass_at?: string;
}

type PassStatus = "ok" | "failed" | "timeout" | "partial" | "cancelled" | "idle";

interface WorkersStore {
  table?: string;
  rows?: number;
  reporters: string[];
}

// Server bodies are narrowed, never cast: a field of the wrong type reads as absent and an
// entry that is not an object is dropped, so a malformed body renders empty, never throws.
const num = (v: unknown): number | undefined => (typeof v === "number" && Number.isFinite(v) ? v : undefined);
const str = (v: unknown): string | undefined => (typeof v === "string" ? v : undefined);
const isPassStatus = (v: unknown): v is PassStatus => typeof v === "string" && Object.hasOwn(PASS_PILL, v);
// The numbers of an object; undefined for anything that is not an object.
const numbers = (v: unknown): Record<string, number> | undefined =>
  isRecord(v)
    ? Object.fromEntries(Object.entries(v).filter((e): e is [string, number] => num(e[1]) !== undefined))
    : undefined;

function parseWorkerRow(name: string | undefined, b: unknown): WorkerRow | null {
  if (name === undefined || !isRecord(b)) return null;
  return {
    name,
    effective: b.effective === true,
    disabled_reason: str(b.disabled_reason),
    interval_seconds: num(b.interval_seconds),
    idle_interval_seconds: num(b.idle_interval_seconds),
    max_pass_seconds: num(b.max_pass_seconds),
    last_run_at: str(b.last_run_at),
    last_duration_ms: num(b.last_duration_ms),
    consecutive_failures: num(b.consecutive_failures),
    total_runs: num(b.total_runs),
    last_error: str(b.last_error),
    last_pass_status: isPassStatus(b.last_pass_status) ? b.last_pass_status : undefined,
    reporting_from: str(b.reporting_from),
    rows_written: num(b.rows_written),
    namespace: str(b.namespace),
    trigger: str(b.trigger),
    counts: numbers(b.counts),
    counts_28d: numbers(b.counts_28d),
    first_pass_at: isRecord(b.counts_28d) ? str(b.counts_28d.first_pass_at) : undefined,
  };
}

/** What the retirement of source copies counted, as `loom workers status` words it: the
 *  newest stored pass and the passes of 28 days, or that no count is recorded. */
function RetirementCounts({ w }: { w: WorkerRow }) {
  const last = w.counts;
  const reading = w.counts_28d;
  if (!last && !reading) return <span className="block mt-0.5">No counts recorded</span>;
  return (
    <>
      {last && (
        <span className="block mt-0.5">
          Last pass: {last.expired_silent ?? 0} expired (worker stopped), {last.expired_waiting ?? 0} expired (waiting
          for a person), {last.silent_over_day ?? 0} not verified for over a day
        </span>
      )}
      {reading && (
        <span className="block mt-0.5">
          Last {reading.days ?? 28} days: at most {reading.silent_over_day_max ?? 0} not verified for over a day in one
          pass; {reading.expired_silent ?? 0} and {reading.expired_waiting ?? 0} expired;{" "}
          {(reading.passes ?? 0).toLocaleString()} passes
          {w.first_pass_at && (
            <>
              {" "}
              since <ListTime time={w.first_pass_at} quiet />
            </>
          )}
        </span>
      )}
    </>
  );
}

/** A `/v1/admin/workers.status` body: `workers` keyed by name (or a list of named rows),
 *  plus what `loom.worker_status` contributed. */
function parseWorkersStatus(d: unknown): { rows: WorkerRow[]; store: WorkersStore | null } {
  if (!isRecord(d)) return { rows: [], store: null };
  const w = d.workers;
  const parsed = Array.isArray(w)
    ? w.map((b) => parseWorkerRow(isRecord(b) ? str(b.name) : undefined, b))
    : isRecord(w)
      ? Object.entries(w).map(([name, b]) => parseWorkerRow(name, b))
      : [];
  const s = d.store;
  const store = isRecord(s)
    ? {
        table: str(s.table),
        rows: num(s.rows),
        reporters: Array.isArray(s.reporters) ? s.reporters.filter((r): r is string => typeof r === "string") : [],
      }
    : null;
  return { rows: parsed.filter((r): r is WorkerRow => r !== null), store };
}

type HealthTab = "workers" | "extraction" | "opmix" | "consolidations" | "namespace" | "repairs" | "projections";
// One name per tab, for its trigger and the document title.
const HEALTH_TABS: Record<HealthTab, string> = {
  workers: "Workers",
  extraction: "Extraction quality",
  opmix: "Operation mix",
  consolidations: "Consolidations",
  namespace: "Namespace",
  repairs: "Repairs",
  projections: "Projection failures",
};

export function Health() {
  const identity = useIdentity();
  const [hasConsolidations, setHasConsolidations] = useState(false);
  // Each operator tab follows the gate of the endpoint it reads: Workers is
  // /v1/admin/workers.status (PLATFORM_ADMIN), Operation mix is ops.health (ORG_ADMIN).
  const whoami = useStore((s) => s.whoami);
  const seesWorkers = hasPlatformAdminClaim(whoami);
  const seesOpMix = hasOrgAdminClaim(whoami);
  // Namespace reads memory.health (VIEWER); every repair is ADMIN, as memory.sweep_expired
  // is, and none reads on open; Projection failures is ORG_ADMIN, like Operation mix.
  // Both are this namespace's, so they stay for every role: a role that cannot read or
  // repair sees the tab with what it needs, and nothing is read for it.
  const roleRead = useNamespaceRoleRead(identity.namespace);
  // With no namespace picked neither has a namespace to read or repair.
  const noNamespace = identity.namespace ? null : NO_NAMESPACE_PICKED;
  const namespaceReason = noNamespace ?? callReason("memory.health", roleRead, whoami, identity.namespace);
  const repairsReason = noNamespace ?? callReason("memory.sweep_expired", roleRead, whoami, identity.namespace);
  const [tab, setTab] = useState<HealthTab>(seesWorkers ? "workers" : "extraction");

  // Drop the consolidations sub-tab entirely until a run has landed, and with no namespace.
  useAbortableEffect(
    (signal, live) => {
      if (!identity.namespace) {
        setHasConsolidations(false);
        return;
      }
      listConsolidations({ org: identity.org, namespace: identity.namespace }, { limit: 1, signal })
        .then((r) => {
          if (live()) setHasConsolidations((r.rows || []).length > 0);
        })
        .catch(() => {
          if (live()) setHasConsolidations(false);
        });
    },
    [identity.org, identity.namespace],
  );

  // A tab gated by the token's claim or by its data can vanish on a switch; Extraction quality is always there.
  const shown: Record<HealthTab, boolean> = {
    workers: seesWorkers,
    extraction: true,
    opmix: seesOpMix,
    consolidations: hasConsolidations,
    namespace: true,
    repairs: true,
    projections: seesOpMix,
  };
  const open = shown[tab] ? tab : "extraction";

  return (
    <PageContainer>
      <div className="mb-6">
        <PageHeader
          title="Health"
          tab={HEALTH_TABS[open]}
          description="Check workers, extraction, and namespace health, and run repairs your role allows."
        />
      </div>
      <AssistantHealthRow />
      <Tabs value={open} onValueChange={(v) => setTab(v as HealthTab)}>
        <Tabs.TriggersList className="mb-5" aria-label="Health">
          {seesWorkers && (
            <TabTrigger value="workers" icon="settings">
              {HEALTH_TABS.workers}
            </TabTrigger>
          )}
          <TabTrigger value="extraction" icon="sparkle">
            {HEALTH_TABS.extraction}
          </TabTrigger>
          {seesOpMix && (
            <TabTrigger value="opmix" icon="pie-chart">
              {HEALTH_TABS.opmix}
            </TabTrigger>
          )}
          {hasConsolidations && (
            <TabTrigger value="consolidations" icon="cards">
              {HEALTH_TABS.consolidations}
            </TabTrigger>
          )}
          <TabTrigger value="namespace" icon="database">
            {HEALTH_TABS.namespace}
          </TabTrigger>
          <TabTrigger value="repairs" icon="refresh">
            {HEALTH_TABS.repairs}
          </TabTrigger>
          {seesOpMix && (
            <TabTrigger value="projections" icon="warning">
              {HEALTH_TABS.projections}
            </TabTrigger>
          )}
        </Tabs.TriggersList>
        {seesWorkers && (
          <Tabs.Content value="workers">
            <WorkersPanel />
          </Tabs.Content>
        )}
        <Tabs.Content value="extraction">
          <ExtractionQualityPanel />
        </Tabs.Content>
        {seesOpMix && (
          <Tabs.Content value="opmix">
            <OpMixPanel />
          </Tabs.Content>
        )}
        {hasConsolidations && (
          <Tabs.Content value="consolidations">
            <ConsolidationsPanel />
          </Tabs.Content>
        )}
        <Tabs.Content value="namespace">
          {namespaceReason ? (
            <p className="m-0 text-sm text-text-muted">{namespaceReason}</p>
          ) : (
            <NamespaceHealthPanel />
          )}
        </Tabs.Content>
        <Tabs.Content value="repairs">
          <RepairsPanel key={`${identity.org}/${identity.namespace}`} unavailable={repairsReason} />
        </Tabs.Content>
        {seesOpMix && (
          <Tabs.Content value="projections">
            <ProjectionFailuresPanel />
          </Tabs.Content>
        )}
      </Tabs>
    </PageContainer>
  );
}

function fmtInterval(seconds: number): string {
  if (seconds <= 0) return "—";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} hr`;
  return `${Math.round(seconds / 86400)} d`;
}

type WorkerStatus = "healthy" | "degraded" | "stalled" | "disabled" | "waiting";

function statusOf(w: WorkerRow): WorkerStatus {
  if (!w.effective) return "disabled";
  if ((w.consecutive_failures ?? 0) > 0) return "degraded";
  // The store's verdict on the last pass counts like a registry failure — a timed-out or
  // failed pass in the workers colour is an issue here, where the operator looks.
  if (w.last_pass_status === "failed" || w.last_pass_status === "timeout" || w.last_pass_status === "partial") {
    return "degraded";
  }
  const lastRun = parseChTime(w.last_run_at);
  if (!lastRun) return "waiting";
  // Stalled = last tick older than 3× the longer of its waits: the interval, or the idle
  // interval a worker that runs back to back (interval 0) keeps when it finds no work.
  // Neither known → healthy. A worker reports when a pass ends, so one whose pass may
  // outlast two waits is given one wait and one whole pass instead.
  const cadence = Math.max(w.interval_seconds ?? 0, w.idle_interval_seconds ?? 0);
  if (cadence > 0) {
    const ageMs = Date.now() - lastRun.getTime();
    if (ageMs > Math.max(cadence * 3, cadence + (w.max_pass_seconds ?? 0)) * 1000) return "stalled";
  }
  return "healthy";
}

// Pill per pass verdict. `ok` needs no pill — the dot says it.
const PASS_PILL: Record<PassStatus, { label: string; state: BadgeState } | null> = {
  ok: null,
  idle: { label: "Idle — ran, nothing to do", state: "neutral" },
  partial: { label: "Partial — a leg failed", state: "warning" },
  timeout: { label: "Timed out at its deadline", state: "danger" },
  failed: { label: "Last pass failed", state: "danger" },
  cancelled: { label: "Cancelled — process stopped mid-pass", state: "warning" },
};

// `deploy:workers:green` → "green"; `iso:w6v3:7864` and other labels as-is.
export function colourOf(label: string | undefined | null): string {
  if (!label) return "";
  const m = /^deploy:(?:web|workers|dev)(?::([a-z0-9-]+))?$/i.exec(label);
  if (m) return m[1] || label;
  return label;
}

function fmtDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.round(ms / 60000)} min`;
}

/** What the Workers panel says to a token short of platform admin, in place of the workers. */
const NEEDS_PLATFORM_ADMIN =
  "Needs platform admin: the workers serve every org on this Loom. An operator of it can grant that.";

// A worker's interval is in its own column ("Every"), so the pass line keeps to the pass.
const WORKER_HEADERS = [
  { label: "Worker" },
  { label: "Status", width: "300px" },
  { label: "Last pass" },
  { label: "Every", width: "80px" },
];

export function WorkersPanel() {
  const [rows, setRows] = useState<WorkerRow[] | null>(null);
  const [store, setStore] = useState<WorkersStore | null>(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [showAll, setShowAll] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // workers.status is on `admin_router`, which admits a platform admin alone
  // (`server/insights/app/admin_routes.py::require_admin`). Without that claim the panel
  // says what it needs and reads nothing (the dashboard never issues a request the token
  // cannot make).
  const whoami = useStore((s) => s.whoami);
  const canReadWorkers = hasPlatformAdminClaim(whoami);
  // Refresh keeps the workers on screen, marked busy, until the read answers.
  const [refreshing, setRefreshing] = useState(false);

  useAbortableEffect(
    (signal, live) => {
      if (!canReadWorkers) return;
      setRefreshing(true);
      setError(null);
      getJson<unknown>("/v1/admin/workers.status", { signal })
        .then((d) => {
          if (!live()) return;
          const parsed = parseWorkersStatus(d);
          setStore(parsed.store);
          setRows(parsed.rows);
        })
        .catch((e) => {
          if (live()) setError(e);
        })
        .finally(() => {
          if (live()) setRefreshing(false);
        });
    },
    [refreshKey, canReadWorkers],
  );

  if (!canReadWorkers) return <p className="m-0 text-sm text-text-muted">{NEEDS_PLATFORM_ADMIN}</p>;

  const issues = (rows || []).filter((w) => {
    const s = statusOf(w);
    return s === "degraded" || s === "stalled";
  });
  const effective = (rows || []).filter((w) => w.effective);
  // "all systems running" needs a report from somewhere — this process's registry or the
  // store — not merely a configured worker list.
  const reporting = effective.filter((w) => !!w.last_run_at);
  const allHealthy = rows !== null && issues.length === 0 && reporting.length > 0;
  const colours = Array.from(new Set((store?.reporters ?? []).filter(Boolean).map(colourOf)));

  // Hide disabled-by-config rows unless "Show all" is on.
  const visible = (rows || []).filter(
    (w) => showAll || w.effective || (w.disabled_reason && w.disabled_reason !== "disabled_by_setting"),
  );
  const hiddenByConfig = (rows || []).length - visible.length;

  return (
    <div>
      <ListToolbar
        label="Workers status"
        search={false}
        count={
          !error && rows !== null && visible.length > 0
            ? `${visible.length} ${visible.length === 1 ? "worker" : "workers"}`
            : undefined
        }
      >
        <ScopeBadge kind="loom-wide" />
        {/* With no rows at all the empty state below says it. */}
        {!error &&
          rows !== null &&
          rows.length > 0 &&
          (allHealthy ? (
            <Badge text="All systems running" state="success" />
          ) : issues.length > 0 ? (
            <Badge text={`${issues.length} ${issues.length === 1 ? "issue" : "issues"}`} state="danger" />
          ) : (
            <span className="truncate text-sm text-text-muted">No workers reporting</span>
          ))}
        <BusyButton
          type="secondary"
          htmlType="button"
          iconLeft="refresh"
          onClick={() => setRefreshKey((k) => k + 1)}
          busy={refreshing}
          className="ml-auto shrink-0"
        >
          Refresh
        </BusyButton>
      </ListToolbar>
      {!error && rows !== null && colours.length > 0 && (
        <p className="mb-3 text-xs text-text-muted" data-testid="reporting-colours">
          Reporting from {colours.join(", ")}
          {store?.rows ? (
            <>
              {" "}
              · {store.rows} {store.rows === 1 ? "row" : "rows"} in {store.table || "loom.worker_status"}
            </>
          ) : null}
        </p>
      )}
      {!!error && <ListState kind="error" things="workers" error={error} onRetry={() => setRefreshKey((k) => k + 1)} />}
      {!error && rows === null && (
        <Table
          aria-label="Workers"
          aria-busy
          size="sm"
          headers={WORKER_HEADERS}
          rows={[]}
          noDataMessage={<TableSkeleton label="Loading workers" />}
        />
      )}
      {!error && rows !== null && (rows.length === 0 || visible.length === 0) && (
        <ListState
          kind="empty"
          icon="settings"
          title={rows.length === 0 ? "No workers reporting" : "Nothing to show"}
          description={
            rows.length === 0 ? "No worker status came back for this page." : "All workers are disabled in config."
          }
          action={rows.length > 0 ? { label: "Show all", onClick: () => setShowAll(true) } : undefined}
        />
      )}
      {!error && rows !== null && rows.length > 0 && reporting.length === 0 && effective.length > 0 && (
        <Alert
          role="status"
          className="mb-3"
          state="neutral"
          size="small"
          text={
            <>
              <strong>No pass reported yet.</strong> This page found no finished pass in this process or in
              loom.worker_status for the last 7 days.
            </>
          }
        />
      )}
      {!error && rows !== null && visible.length > 0 && (
        <div className="space-y-1.5" data-testid="workers-list" aria-busy={refreshing || undefined}>
          <Table
            aria-label="Workers"
            size="sm"
            headers={WORKER_HEADERS}
            rows={visible.map((w) => {
              const status = statusOf(w);
              const info = WORKER_INFO[w.name] || {
                label: w.name.replace(/_/g, " "),
                blurb: "Background worker.",
              };
              const pill = w.last_pass_status ? PASS_PILL[w.last_pass_status] : null;
              const from = colourOf(w.reporting_from);
              const written = w.rows_written ?? 0;
              return {
                id: w.name,
                isDisabled: status === "disabled",
                items: [
                  {
                    overflowMode: "wrap",
                    label: (
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="text-sm font-medium text-text">{info.label}</span>
                          <span className="text-xs text-text-muted font-mono">{w.name}</span>
                        </div>
                        <div className="text-xs text-text-muted mt-0.5">{info.blurb}</div>
                      </div>
                    ),
                  },
                  {
                    overflowMode: "wrap",
                    label: (
                      <div className="flex items-center gap-1.5 flex-wrap">
                        {status === "healthy" && !pill && <Badge size="sm" state="success" text="Healthy" />}
                        {(w.consecutive_failures ?? 0) > 0 && (
                          <Badge
                            size="sm"
                            state="danger"
                            text={`${w.consecutive_failures} consecutive failure${(w.consecutive_failures ?? 0) === 1 ? "" : "s"}${(w.consecutive_failures ?? 0) >= 3 ? ", degraded" : ""}`}
                          />
                        )}
                        {pill && status !== "disabled" && <Badge size="sm" state={pill.state} text={pill.label} />}
                        {status === "stalled" && (
                          <Badge size="sm" state="warning" text="Stalled — overdue for a tick" />
                        )}
                        {status === "disabled" && (
                          <Badge
                            size="sm"
                            state="disabled"
                            text={
                              w.disabled_reason === "disabled_by_setting"
                                ? "Off in config"
                                : w.disabled_reason || "Disabled"
                            }
                          />
                        )}
                      </div>
                    ),
                  },
                  {
                    overflowMode: "wrap",
                    label:
                      status === "disabled" ? (
                        <span className="text-xs text-text-muted">—</span>
                      ) : (
                        <div className="text-xs text-text-muted tabular">
                          {w.last_run_at ? (
                            <>
                              Last ran <ListTime time={w.last_run_at} quiet />
                              {w.last_duration_ms != null && <> · took {fmtDuration(w.last_duration_ms)}</>}
                              {written > 0 && <> · {written.toLocaleString()} rows written</>}
                              {w.total_runs != null && <> · {w.total_runs.toLocaleString()} runs total</>}
                              {from && (
                                <>
                                  {" "}
                                  · reporting from{" "}
                                  <span className="font-mono">
                                    {from}
                                    {from !== w.reporting_from && (
                                      <span className="sr-only"> ({w.reporting_from})</span>
                                    )}
                                  </span>
                                </>
                              )}
                              {/* A collection by its address, the name an operator looks for. */}
                              {w.namespace && (
                                <>
                                  {" "}
                                  ·{" "}
                                  {isCollectionName(w.namespace) ? "last collection reached" : "last namespace reached"}
                                  : <span className="font-mono">{w.namespace}</span>
                                </>
                              )}
                              {w.trigger === "manual" && <> · manual run</>}
                            </>
                          ) : (
                            <>No pass reported yet</>
                          )}
                          {w.last_error && status !== "healthy" && (
                            <span className="block text-danger mt-0.5">Error: {w.last_error.slice(0, 200)}</span>
                          )}
                          {w.name === RETIRE_WORKER && <RetirementCounts w={w} />}
                        </div>
                      ),
                  },
                  {
                    label: (
                      <span className="text-xs text-text-muted tabular">
                        {w.interval_seconds === 0
                          ? "back to back"
                          : w.interval_seconds
                            ? fmtInterval(w.interval_seconds)
                            : "—"}
                      </span>
                    ),
                  },
                ],
              };
            })}
          />
          {hiddenByConfig > 0 && !showAll && (
            <Button type="empty" htmlType="button" fillWidth iconLeft="eye" onClick={() => setShowAll(true)}>
              {`Show ${hiddenByConfig} worker${hiddenByConfig === 1 ? "" : "s"} disabled in config`}
            </Button>
          )}
          {showAll && hiddenByConfig === 0 && (
            <Button type="empty" htmlType="button" fillWidth iconLeft="eye-closed" onClick={() => setShowAll(false)}>
              Hide config-disabled workers
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

// How agents in this namespace spend their calls. A healthy memory policy reads less and
// revises more; an append-only bank or a polling read load shows up here before it shows
// up as stale answers.
const CLASS_INFO: Record<string, { label: string; blurb: string }> = {
  create: { label: "Create", blurb: "New memories, one at a time, from messages or in bulk, and new records" },
  read: { label: "Read", blurb: "Gets, searches, questions, lists, session context and facts" },
  update: { label: "Update", blurb: "Revisions of an existing memory" },
  annotate: { label: "Annotate", blurb: "Links, evidence, verification and pins on existing memories" },
  delete: { label: "Delete", blurb: "Deletes, clears, demotions and redactions" },
  scratchpad: { label: "Scratchpad", blurb: "A run's working notes" },
  maintain: { label: "Maintain", blurb: "Consolidation, deduplication, reindexing and sweeps" },
  other: { label: "Other", blurb: "Anything not classified above" },
};

/** The `op_mix` check's data block, or null when it is not one (a failed check carries none,
 *  or a proxy rewrote it): the panel then reads "check failed" instead of throwing mid-render. */
export function parseOpMix(d: unknown): OpMixData | null {
  if (!isRecord(d)) return null;
  const window_days = num(d.window_days);
  const writes = num(d.writes);
  const agents = num(d.agents);
  if (window_days === undefined || writes === undefined || agents === undefined) return null;
  const counts: Record<string, number> = {};
  if (isRecord(d.counts)) {
    for (const [k, v] of Object.entries(d.counts)) {
      const n = num(v);
      if (n !== undefined) counts[k] = n;
    }
  }
  const top: OpMixData["top"] = [];
  if (Array.isArray(d.top)) {
    for (const t of d.top) {
      if (!isRecord(t)) continue;
      const operation = str(t.operation);
      const cls = str(t.class);
      const count = num(t.count);
      if (operation !== undefined && cls !== undefined && count !== undefined)
        top.push({ operation, class: cls, count });
    }
  }
  return {
    window_days,
    counts,
    writes,
    reads_per_write: num(d.reads_per_write) ?? null,
    update_share: num(d.update_share) ?? null,
    agents,
    top,
  };
}

/** ops.health's op_mix answer, with the scope it was read for: a report ({check, data}), a
 *  check the server ran but could not compute (data: null — status "fail", detail says
 *  why), or null when the request was refused (an answer always carries the op_mix
 *  check). Any other failed read is said as one. */
export function OpMixPanel() {
  const identity = useIdentity();
  const [pickedScope, setPickedScope] = useState<"namespace" | "org">("namespace");
  // With no namespace picked the org is the only scope there is.
  const scope = identity.namespace ? pickedScope : "org";
  const [op, setOp] = useState<
    { check: OpsHealthCheck; data: OpMixData | null; scope: typeof scope } | null | undefined
  >(undefined);
  const [error, setError] = useState<unknown>(null);
  // Retry reads again through the effect.
  const [reads, setReads] = useState(0);
  // A scope toggle keeps the mix (and the toggle) on screen, marked busy, until it answers;
  // another namespace starts over, during render, so its figures never draw under the new
  // namespace's badge.
  const [refreshing, setRefreshing] = useState(false);
  const opKey = `${identity.org}/${identity.namespace}`;
  const [opFor, setOpFor] = useState(opKey);
  if (opFor !== opKey) {
    setOpFor(opKey);
    setOp(undefined);
    setError(null);
  }

  useAbortableEffect(
    (signal, live) => {
      setRefreshing(true);
      setError(null);
      const asked = scope;
      getOpsHealth(
        { org: identity.org, namespace: identity.namespace },
        { namespace: scope === "namespace" ? identity.namespace : null, signal },
      )
        .then((r) => {
          if (!live()) return;
          const check = r.checks.find((c) => c.name === "op_mix");
          // Every answer carries the op_mix check: one without it is a failed read.
          if (check) setOp({ check, data: parseOpMix(check.data), scope: asked });
          else setError(new Error("The health check answered without the operation mix"));
        })
        .catch((e) => {
          if (!live()) return;
          // A refusal is the role, said as such; any other failure is a failed read.
          if (e instanceof ApiError && e.status === 403) setOp(null);
          else setError(e);
        })
        .finally(() => {
          if (live()) setRefreshing(false);
        });
    },
    [identity.org, identity.namespace, scope, reads],
  );

  if (op === undefined && !error)
    return (
      <LoadingSkeleton label="Loading the operation mix">
        <Skeleton className="h-40 w-full" />
      </LoadingSkeleton>
    );
  // The scope row stays above every state: a scope whose read failed is left with it. Its
  // badge names the scope of what is shown: the read's scope over a report or a failed
  // check (a toggle's read has not yet replaced it), the asked one over a failed read.
  const scopeRow = (shown: typeof scope, summary?: ReactNode) => (
    <div className="flex flex-wrap items-center gap-3">
      {shown === "namespace" ? (
        <ScopeBadge kind="namespace" value={identity.namespace} />
      ) : (
        <Badge size="sm" state="neutral" text={`org · ${identity.org}`} />
      )}
      {identity.namespace && (
        <ButtonGroup
          aria-label="Operation mix scope"
          options={[
            { value: "namespace", label: "This namespace" },
            { value: "org", label: "Whole org" },
          ]}
          selected={scope}
          onClick={(value) => setPickedScope(value === "org" ? "org" : "namespace")}
        />
      )}
      {summary}
    </div>
  );
  const withScope = (shown: typeof scope, body: ReactNode) => (
    <div className="space-y-4" aria-busy={refreshing || undefined}>
      {scopeRow(shown)}
      {body}
    </div>
  );
  if (error)
    return withScope(
      scope,
      <ListState kind="error" things="the operation mix" error={error} onRetry={() => setReads((n) => n + 1)} />,
    );
  if (!op) {
    return withScope(
      scope,
      <EmptyState
        icon="pie-chart"
        title="Operation mix unavailable"
        description="Only an org admin can see the operation mix."
      />,
    );
  }
  const { check, data } = op;
  if (data === null) {
    // The check's detail is the read for op.scope, which the badge names.
    return withScope(
      op.scope,
      <EmptyState
        icon="pie-chart"
        title="Operation mix check failed"
        description={check.repair ? `${check.detail} — ${check.repair}` : check.detail}
      />,
    );
  }
  const total = Object.values(data.counts).reduce((a, b) => a + b, 0);
  const classes = ["create", "read", "update", "annotate", "delete", "scratchpad", "maintain", "other"].filter(
    (k) => (data.counts[k] ?? 0) > 0,
  );
  const tone = check.status === "ok" ? "bg-success" : check.status === "warn" ? "bg-warn" : "bg-danger";
  const fmt = (n: number) => n.toLocaleString();
  return (
    <div className="space-y-4" aria-busy={refreshing || undefined}>
      {scopeRow(
        op.scope,
        <span className="text-xs text-text-muted">
          last {data.window_days} d · {fmt(total)} calls · {data.agents} agent{data.agents === 1 ? "" : "s"}
        </span>,
      )}

      <div className="rounded-xl border border-border bg-surface p-4">
        <div className="flex items-start gap-2">
          <span className={`mt-1.5 inline-block h-2 w-2 rounded-full ${tone}`} />
          <div className="text-sm">
            <div className="font-medium">{check.detail}</div>
            {check.repair && <div className="text-text-muted mt-0.5">{check.repair}</div>}
          </div>
        </div>
        <div className="mt-4 grid grid-cols-2 sm:grid-cols-3 gap-3 text-sm">
          <Stat
            label="Reads per write"
            value={data.reads_per_write === null ? "—" : data.reads_per_write.toFixed(1)}
            hint="a well-tuned agent reads less per write over time"
          />
          <Stat
            label="Update share"
            value={data.update_share === null ? "—" : `${(data.update_share * 100).toFixed(2)}%`}
            hint="revisions ÷ (creates + revisions); a bank that never revises only grows"
          />
          <Stat label="Deletes" value={fmt(data.counts.delete ?? 0)} hint="deletes are normally a small share" />
        </div>
      </div>

      {total > 0 && (
        <div className="rounded-xl border border-border bg-surface p-4">
          <div className="flex h-3 w-full overflow-hidden rounded-full bg-surface-2">
            {classes.map((k) => (
              <div
                key={k}
                className={`${CLASS_BAR[k]} h-full`}
                style={{ width: `${(100 * data.counts[k]) / total}%` }}
              />
            ))}
          </div>
          <div className="mt-3 grid grid-cols-2 sm:grid-cols-4 gap-x-4 gap-y-2 text-xs">
            {classes.map((k) => (
              <div key={k} className="flex items-start gap-2">
                <span className={`mt-1 inline-block h-2 w-2 rounded-sm ${CLASS_BAR[k]}`} />
                <div>
                  <div className="font-medium">
                    {CLASS_INFO[k].label} <span className="text-text-muted tabular-nums">{fmt(data.counts[k])}</span>
                  </div>
                  <div className="text-text-muted">{CLASS_INFO[k].blurb}</div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {data.top.length > 0 && (
        <Table
          size="sm"
          headers={[{ label: "Operation" }, { label: "Class" }, { label: "Calls", width: "120px" }]}
          rows={data.top.map((t) => ({
            id: t.operation,
            items: [
              { label: <span className="font-mono text-xs">{t.operation}</span> },
              { label: CLASS_INFO[t.class]?.label ?? t.class },
              { label: <span className="tabular-nums">{fmt(t.count)}</span> },
            ],
          }))}
        />
      )}
    </div>
  );
}

const CLASS_BAR: Record<string, string> = {
  create: "bg-cat-4",
  read: "bg-text-muted",
  update: "bg-cat-6",
  annotate: "bg-cat-5",
  delete: "bg-cat-7",
  scratchpad: "bg-cat-3",
  maintain: "bg-text-muted",
  other: "bg-text-muted",
};

export function ConsolidationsPanel() {
  const identity = useIdentity();
  const [rows, setRows] = useState<ConsolidationRunRow[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      setRows(null);
      setError(null);
      listConsolidations(
        { org: identity.org, namespace: identity.namespace },
        { limit: CONSOLIDATION_RUNS_LIMIT, signal },
      )
        .then((r) => {
          if (live()) setRows(r.rows || []);
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity.org, identity.namespace, reload],
  );

  if (error) {
    return <ListState kind="error" things="consolidations" error={error} onRetry={() => setReload((n) => n + 1)} />;
  }
  if (rows === null)
    return (
      <LoadingSkeleton label="Loading consolidations">
        <Skeleton className="h-40 w-full" />
      </LoadingSkeleton>
    );
  return (
    <div>
      <div className="mb-3">
        <ScopeBadge kind="namespace" value={identity.namespace} />
      </div>
      <ConsolidationsTable rows={rows} />
    </div>
  );
}

/** A summary's link that did not open the drawer, with why. It holds the run as the read
 *  answered it, so the line shows under that run alone. */
interface Unopened {
  run: ConsolidationRunRow;
  text: string;
}

function ConsolidationsTable({ rows }: { rows: ConsolidationRunRow[] }) {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  // The summary link pressed last, until its read answered. A later press, in the same row
  // or another, replaces it: the answer of the one before is dropped, so the drawer opens
  // on the summary pressed last.
  const [asked, setAsked] = useState<{ run: ConsolidationRunRow } | null>(null);
  const [unopened, setUnopened] = useState<Unopened | null>(null);

  useAbortableEffect(
    (_signal, live) => {
      if (!asked) return;
      const { run } = asked;
      const say = (text: string) => live() && setUnopened({ run, text });
      // The row is only named here, so a high-sensitivity value is not read. The read takes
      // no signal: the client then bounds it, so a read that stalls ends as a failure the
      // line says, and `live` drops the answer of a press that a later one replaced.
      getMemoryById(identity.org, run.output_memory_id, { omit_high_value: true })
        .then((row) => {
          if (!live()) return;
          // The drawer reads by key in the header's namespace: a row the read does not find
          // there is not opened.
          if (!row.found || row.namespace !== identity.namespace) say(words.UNOPENED);
          else inspect(row.memory_key, { agent: row.agent, userId: row.user_id, sessionId: row.session_id });
        })
        .catch((e: unknown) => say(words.couldNotOpen(errorLine(e, { read: true }))));
    },
    [asked],
  );

  if (rows.length === 0) {
    return <ListState kind="empty" icon="cards" title={words.NO_RUNS_TITLE} description={words.NO_RUNS_DESCRIPTION} />;
  }
  const openMemory = (run: ConsolidationRunRow) => {
    setUnopened(null);
    setAsked({ run });
  };
  return (
    <>
      <Table
        aria-label={words.RUNS_TABLE}
        size="sm"
        headers={[
          { label: "Status", width: "110px" },
          { label: "Output key" },
          { label: "Sources", width: "90px" },
          { label: "Tokens", width: "90px" },
          { label: "Duration", width: "100px" },
          { label: "When", width: "120px" },
        ]}
        rows={rows.map((r) => ({
          id: r.run_id,
          items: [
            {
              label: (
                <Badge size="sm" text={words.runStatusLabel(r.status)} state={RUN_STATE.get(r.status) ?? "neutral"} />
              ),
            },
            {
              label: (
                <RunDetails run={r} unopened={unopened?.run === r ? unopened.text : null} onOpenMemory={openMemory} />
              ),
              overflowMode: "wrap",
            },
            { label: <span className="tabular">{r.cluster_size}</span> },
            { label: <span className="tabular">{(r.tokens_in ?? 0) + (r.tokens_out ?? 0)}</span> },
            { label: <span className="tabular">{r.duration_ms}ms</span> },
            { label: <ListTime time={r.ran_at} quiet className="text-text-muted" /> },
          ],
        }))}
      />
      {/* The op has no cursor: a full read may leave older runs out, and nothing reaches them. */}
      {rows.length >= CONSOLIDATION_RUNS_LIMIT && (
        <p className="mt-2 text-xs text-text-muted">{words.newestRuns(CONSOLIDATION_RUNS_LIMIT)}</p>
      )}
    </>
  );
}

// A map, so a status that happens to name an object member has no state.
const RUN_STATE = new Map<string, BadgeState>([
  ["written", "success"],
  ["failed", "danger"],
  ["skipped", "warning"],
]);

/** What the server answers as the id of a run that wrote no summary. */
const NO_MEMORY_ID = "00000000-0000-0000-0000-000000000000";

/** How many merged keys a run's details list before they say how many more there are. */
const KEYS_SHOWN = 10;

/**
 * A run's output key, why it failed or was skipped on one line and, behind "Details", what
 * the list answered about it: the whole reason, the memories it merged or left, the memory
 * it wrote and the model that merged. The reason sits in this cell, the table's one
 * column without a fixed width: beside the docked assistant the fixed columns leave no
 * width to give the Status column. The read of a pressed "Open memory" and its line are
 * the table's, so one read is in flight for all rows; this holds only whether it is open.
 */
function RunDetails({
  run,
  unopened,
  onOpenMemory,
}: {
  run: ConsolidationRunRow;
  /** Why this run's summary did not open, when it was the one pressed last. */
  unopened: string | null;
  onOpenMemory: (run: ConsolidationRunRow) => void;
}) {
  const [open, setOpen] = useState(false);
  // A field a malformed body lacks reads as empty.
  const reason = str(run.failure_reason) ?? "";
  const keys = Array.isArray(run.source_memory_keys) ? run.source_memory_keys : [];
  const wrote = str(run.output_memory_id) ?? "";
  const wroteId = wrote === NO_MEMORY_ID ? "" : wrote;
  const model = str(run.llm_model) ?? "";
  const hasDetails = !!reason || keys.length > 0 || !!wroteId || !!model;
  const rest = keys.length - KEYS_SHOWN;

  return (
    <div className="min-w-0">
      <div className="break-all font-mono text-xs">{run.output_memory_key || "—"}</div>
      {/* A cut line is a tab stop whose tooltip holds the whole reason. `w-0 min-w-full`
          takes the width the cell has and asks for none of its own. */}
      {reason && (
        <TextClamp
          text={reason}
          lines={1}
          max={200}
          reach="tooltip"
          className={`mt-1 w-0 min-w-full text-xs ${run.status === "failed" ? "text-danger" : "text-text-muted"}`}
        />
      )}
      {hasDetails && (
        <Button
          type="empty"
          htmlType="button"
          iconLeft={open ? "chevron-down" : "chevron-right"}
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
        >
          {words.DETAILS}
        </Button>
      )}
      {hasDetails && open && (
        <div className="mt-2 max-w-full p-2 text-xs text-text-muted bg-surface-2 rounded overflow-x-auto leading-relaxed">
          <MetaList>
            {reason && (
              <MetaRow label={words.WHY} className="whitespace-pre-wrap">
                {reason}
              </MetaRow>
            )}
            {keys.length > 0 && (
              // Only a run that wrote its summary merged them.
              <MetaRow label={run.status === "written" ? words.MERGED_MEMORIES : words.NOT_MERGED}>
                <ul className="m-0 list-none p-0">
                  {keys.slice(0, KEYS_SHOWN).map((key, i) => (
                    // Keyed by position: one key merged from two sessions is listed twice.
                    <li key={i} className="break-all font-mono">
                      {key}
                    </li>
                  ))}
                </ul>
                {rest > 0 && <div>{words.andMore(rest)}</div>}
              </MetaRow>
            )}
            {wroteId && (
              <MetaRow label={words.WROTE}>
                <span className="mr-2 break-all font-mono">{wroteId}</span>
                <Link
                  component="button"
                  type="button"
                  size="sm"
                  aria-label={words.openMemoryNamed(run.output_memory_key)}
                  onClick={() => onOpenMemory(run)}
                >
                  {words.OPEN_MEMORY}
                </Link>
              </MetaRow>
            )}
            {model && (
              <MetaRow label={words.MODEL} mono>
                {model}
              </MetaRow>
            )}
          </MetaList>
          {unopened !== null && (
            <div role="status" className="mt-1">
              {unopened}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// Per-namespace approve/reject ratio for the learnings queue.
function ExtractionQualityPanel() {
  const identity = useStore((s) => s.identity);
  const [rows, setRows] = useState<ExtractionQualityRow[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  // Refresh re-runs the effect, so a refresh superseded by an org switch is aborted and its
  // answer dropped like any other stale read.
  const [refreshKey, setRefreshKey] = useState(0);
  // Refresh keeps the figures on screen, marked busy, until the read answers.
  const [refreshing, setRefreshing] = useState(false);

  useAbortableEffect(
    (signal, live) => {
      if (!identity) return;
      setError(null);
      setRefreshing(true);
      getExtractionQuality({ org: identity.org }, { signal })
        .then((r) => {
          if (live()) setRows(r.rows || []);
        })
        .catch((e: unknown) => {
          if (live()) setError(e);
        })
        .finally(() => {
          if (live()) setRefreshing(false);
        });
    },
    [identity?.org, refreshKey],
  );

  if (!identity) return null;
  if (error) {
    return (
      <ListState kind="error" things="extraction quality" error={error} onRetry={() => setRefreshKey((k) => k + 1)} />
    );
  }
  if (rows === null) {
    return (
      <LoadingSkeleton label="Loading extraction quality">
        <div className="space-y-2">
          <Skeleton className="h-10" />
          <Skeleton className="h-10" />
        </div>
      </LoadingSkeleton>
    );
  }
  if (rows.length === 0) {
    return (
      <ListState
        kind="empty"
        icon="sparkle"
        title="No extraction activity yet"
        description="Nothing has been extracted from saved conversations yet. Once it starts, this panel shows how many candidates were proposed, approved and rejected, so you can tune extraction for signal."
        details={<>Candidates land in the review queue and the approve / reject counts are tracked here.</>}
      />
    );
  }

  const totalPending = rows.reduce((a, r) => a + r.pending, 0);
  const totalPromoted = rows.reduce((a, r) => a + r.promoted, 0);
  const totalRejected = rows.reduce((a, r) => a + r.rejected, 0);
  const totalDecided = totalPromoted + totalRejected;
  const orgRatio = totalDecided > 0 ? totalPromoted / totalDecided : 0;

  return (
    <div className="space-y-4" aria-busy={refreshing || undefined}>
      <div className="grid grid-cols-4 gap-3">
        <Stat label="Pending" value={totalPending} hint="awaiting review" />
        <Stat label="Promoted" value={totalPromoted} hint="approved → memory" />
        <Stat label="Rejected" value={totalRejected} hint="dropped on review" />
        <Stat
          label="Approve ratio"
          value={totalDecided > 0 ? (orgRatio * 100).toFixed(0) + "%" : "—"}
          hint={totalDecided < 10 ? `${totalDecided}/10 decisions for signal` : orgRatio < 0.3 ? "low" : "healthy"}
          error={totalDecided >= 10 && orgRatio < 0.3}
        />
      </div>
      <div className="flex items-center justify-between">
        <div className="text-xs text-text-muted">By namespace, org={identity.org}</div>
        <BusyButton
          type="secondary"
          htmlType="button"
          iconLeft="refresh"
          onClick={() => setRefreshKey((k) => k + 1)}
          busy={refreshing}
        >
          Refresh
        </BusyButton>
      </div>
      <Table
        size="sm"
        headers={[
          { label: "Namespace" },
          { label: "Pending", width: "100px" },
          { label: "Promoted", width: "100px" },
          { label: "Rejected", width: "100px" },
          { label: "Approve", width: "100px" },
        ]}
        rows={rows.map((r) => {
          const decided = r.promoted + r.rejected;
          const low = decided >= 10 && r.approve_ratio < 0.3;
          return {
            id: r.namespace,
            items: [
              { label: <span className="font-mono text-xs">{r.namespace}</span> },
              { label: <span className="tabular">{r.pending}</span> },
              { label: <span className="tabular">{r.promoted}</span> },
              { label: <span className="tabular">{r.rejected}</span> },
              {
                label: (
                  <span className={`tabular ${low ? "text-warn" : ""}`}>
                    {decided > 0 ? (r.approve_ratio * 100).toFixed(0) + "%" : "—"}
                  </span>
                ),
              },
            ],
          };
        })}
      />
    </div>
  );
}
