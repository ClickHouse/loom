import { useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Table } from "@clickhouse/click-ui/Table";
import { vectorSearchReport, type VectorSearchReport, type VectorSearchReportEntry } from "../../api";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { useIdentity, useStore } from "../../lib/state";
import { hasPlatformAdminClaim } from "../../lib/role";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import {
  CLASS_LABEL,
  METHOD_LABEL,
  METHOD_SHORT,
  bindingText,
  noRecommendationText,
  percent,
  scopeLabel,
  size,
  vectorSettingsLink,
} from "../../lib/vectorMethods";
import { PageLink } from "../../components/PageLink";
import { Skeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { LoadingSkeleton } from "../../components/ui";

// The scopes a page holds; "Load more" reads the next.
const PAGE_SIZE = 50;

/** The line above the table, as the CLI words it; none for a whole page with rows. */
export function reportState(
  page: Pick<VectorSearchReport, "degraded" | "last_pass_at" | "report_share" | "entries">,
): string[] {
  const noted = (effect: string) => (page.degraded ?? []).some((d) => d.startsWith(`knowledge: ${effect}`));
  const lines: string[] = [];
  if (noted("watch_unread")) lines.push("Partial: the threshold watch could not be read.");
  else if (page.last_pass_at === null) lines.push("Not evaluated yet: the threshold watch has not completed a pass.");
  else if (noted("watch_stale"))
    lines.push(
      `Partial: the threshold watch last completed a pass at ${new Date(page.last_pass_at).toLocaleString()}.`,
    );
  if (noted("restricted_unread")) lines.push("Partial: the namespaces your organization restricts could not be read.");
  if (lines.length === 0 && page.entries.length === 0)
    lines.push(`No scope is past ${percent(page.report_share)}% of its threshold.`);
  return lines;
}

function cost(e: VectorSearchReportEntry): string {
  if (!e.cost) return "—";
  return `${size(e.cost.memory_bytes)}, ${Math.max(1, Math.round(e.cost.build_seconds / 60))} min`;
}

/** The method set on the scope, and the one searches use where that differs (an index not
 *  built or not loaded yet). */
function MethodCell({ e }: { e: VectorSearchReportEntry }) {
  return (
    <span className="whitespace-normal">
      {METHOD_LABEL[e.configured]}
      {e.serving !== e.configured && (
        <span className="block text-xs text-text-muted">{`Serving ${METHOD_SHORT[e.serving]}`}</span>
      )}
    </span>
  );
}

/** Where the scope's method is changed: the Vector search settings of the namespace that
 *  sets it, which list every class and scope; another org's are opened from that org. */
function SettingsCell({ e, org, home }: { e: VectorSearchReportEntry; org: string; home: string }) {
  if (e.org !== org)
    return <span className="whitespace-normal text-text-muted">{`Switch to ${e.org} to change it`}</span>;
  return (
    <PageLink
      {...vectorSettingsLink(e.namespace, home)}
      mono={false}
      label={`Open the Vector search settings of ${e.label || e.namespace}`}
    >
      Vector search
    </PageLink>
  );
}

function row(e: VectorSearchReportEntry, everyOrg: boolean, org: string, home: string) {
  const cells = [
    ...(everyOrg ? [{ label: e.org }] : []),
    { label: <span className="font-mono text-xs">{e.label || e.namespace}</span> },
    { label: CLASS_LABEL[e.vector_class] },
    // The entry's label names its namespace (`repository@branch`), shown in the column before.
    { label: scopeLabel({ scope: e.scope }) },
    { label: <MethodCell e={e} />, overflowMode: "wrap" as const },
    { label: bindingText(e.binding, e.share, METHOD_SHORT[e.serving], e.filtered_share) },
    { label: <span className="tabular-nums">{percent(e.scan_cpu_share)}%</span> },
    { label: <span className="tabular-nums">{fmtInt(Math.round(e.projected_p95_ms))} ms</span> },
    { label: <span className="tabular-nums">{fmtInt(Math.round(e.cpu_ms_per_search))} ms</span> },
    { label: e.filtered_share === null ? "—" : `${percent(e.filtered_share)}%` },
    {
      label: e.recommended.length
        ? e.recommended.map((m) => METHOD_LABEL[m]).join(", ")
        : noRecommendationText(e.scope, e.pending_build, e.graph_refused),
    },
    { label: cost(e) },
    {
      label: (
        <span className="flex flex-wrap gap-1">
          {e.threshold_state !== "clear" && (
            <Badge size="sm" state={e.threshold_state === "over" ? "danger" : "warning"} text={e.threshold_state} />
          )}
          {e.not_helping && <Badge size="sm" state="warning" text="not helping" />}
        </span>
      ),
    },
    { label: <SettingsCell e={e} org={org} home={home} />, overflowMode: "wrap" as const },
  ];
  return { id: `${e.org}/${e.namespace}/${e.vector_class}/${e.scope}`, items: cells };
}

const HEADERS = [
  { label: "Namespace" },
  { label: "Class" },
  { label: "Scope" },
  { label: "Method" },
  { label: "Binding" },
  { label: "Scan CPU share" },
  { label: "Projected p95" },
  { label: "CPU per search" },
  { label: "Filtered" },
  { label: "Recommended" },
  { label: "Cost" },
  { label: "Flags" },
  { label: "Settings" },
];

/** The vector scopes past their method's report share, or whose graph is not helping,
 *  in the server's order (`knowledge.vector_search_report`), with the dashboard's method,
 *  class and scope names, each row of this org linked to the Vector search settings of the
 *  namespace that sets it. An org admin reads its own org; a platform admin can read every
 *  org's. */
export default function HealthIndexMethods() {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const platform = hasPlatformAdminClaim(whoami);
  const [every, setEvery] = useState(false);
  const everyOrg = platform && every;
  const [pages, setPages] = useState<VectorSearchReport[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [more, setMore] = useState(false);
  // A Load more that failed: the pages shown stay, and the button reads the same cursor again.
  const [moreError, setMoreError] = useState<unknown>(null);
  // The Load more in flight: a new selection stops it, so no page of another one is appended.
  const moreRead = useRef<AbortController | null>(null);

  useAbortableEffect(
    (signal, live) => {
      signal.addEventListener("abort", () => moreRead.current?.abort());
      setPages(null);
      setError(null);
      setMore(false);
      setMoreError(null);
      vectorSearchReport({ org: everyOrg ? null : identity.org, page_size: PAGE_SIZE }, { signal })
        .then((page) => live() && setPages([page]))
        .catch((e) => live() && setError(e));
    },
    [identity.org, everyOrg, reads],
  );

  const loadMore = (cursor: string) => {
    const ctl = new AbortController();
    moreRead.current = ctl;
    const live = () => !ctl.signal.aborted;
    setMore(true);
    setMoreError(null);
    vectorSearchReport({ org: everyOrg ? null : identity.org, page_size: PAGE_SIZE, cursor }, { signal: ctl.signal })
      .then((page) => live() && setPages((shown) => [...(shown ?? []), page]))
      .catch((e) => live() && setMoreError(e))
      .finally(() => live() && setMore(false));
  };

  const toggle = platform && (
    <ButtonGroup
      aria-label="Organizations"
      options={[
        { value: "org", label: "This organization" },
        { value: "every", label: "Every organization" },
      ]}
      selected={every ? "every" : "org"}
      onClick={(value) => setEvery(value === "every")}
    />
  );
  if (error) {
    return (
      <div className="space-y-4">
        {toggle}
        {error instanceof ApiError && error.status === 403 ? (
          <p className="m-0 text-sm text-text-muted">{error.serverMessage || error.message}</p>
        ) : (
          <ListState kind="error" things="the index methods" error={error} onRetry={() => setReads((n) => n + 1)} />
        )}
      </div>
    );
  }
  if (pages === null) {
    return (
      <div className="space-y-4">
        {toggle}
        <LoadingSkeleton label="Loading the index methods">
          <Skeleton className="h-40 w-full" />
        </LoadingSkeleton>
      </div>
    );
  }
  const last = pages[pages.length - 1];
  const next = last.next_cursor;
  const entries = pages.flatMap((p) => p.entries);
  const degraded = [...new Set(pages.flatMap((p) => p.degraded ?? []))];
  const state = reportState({ ...last, degraded, entries });
  const headers = everyOrg ? [{ label: "Organization" }, ...HEADERS] : HEADERS;
  return (
    <div className="space-y-4">
      {toggle}
      {state.map((line) => (
        <p key={line} className="m-0 text-sm text-text-muted">
          {line}
        </p>
      ))}
      {entries.length > 0 && (
        <Table
          aria-label="Index methods"
          size="sm"
          headers={headers}
          rows={entries.map((e) => row(e, everyOrg, identity.org, identity.namespace))}
        />
      )}
      {moreError !== null && (
        <p role="alert" className="m-0 break-words text-sm">
          Couldn't load more index methods: {errorLine(moreError, { read: true })}
        </p>
      )}
      {next && (
        <Button type="secondary" disabled={more} onClick={() => loadMore(next)}>
          {moreError === null ? "Load more" : "Retry"}
        </Button>
      )}
    </div>
  );
}
