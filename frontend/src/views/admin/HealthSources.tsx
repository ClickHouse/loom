import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import { Table } from "@clickhouse/click-ui/Table";
import {
  listKnowledgeSources,
  listOrgSources,
  syncKnowledgeSourceNow,
  type OrgDuplicateRow,
  type OrgSourcePage,
  type OrgSourcesRequest,
  type OrgSourceTotals,
} from "../../api/knowledgeSources";
import { listLiveSources, LIVE_SOURCES_MAX, type LiveSourceColumns } from "../../api/live";
import { ColumnValue } from "../../components/ColumnValue";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { MenuTrigger } from "../../components/ui/Menu";
import { SectionHeading } from "../../components/ui/SectionHeading";
import { ApiError, errorRequestId } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { useVisiblePoll } from "../../lib/hooks";
import {
  kindLabel,
  laggingLine,
  pathWord,
  rateWords,
  statusBadge,
  syncBadge,
  TIP_LINE_STATUSES,
  type FailedCounts,
  type FailureClass,
  type KnowledgeSource,
  type KnowledgeSourceProgress,
  type KnowledgeSourceRate,
  type SyncBadge,
  type SyncProbe,
} from "../../lib/knowledgeSources";
import { breakerLine } from "../../lib/liveSources";
import { refusedField } from "../../lib/notApplied";
import { isOpAbsent } from "../../lib/opAbsent";
import { orgWideAdmin } from "../../lib/namespaceUpdate";
import { progressWords } from "../../lib/sourceColumns";
import {
  breakerCell,
  DETAIL_CUT,
  DUPLICATE_COLUMNS,
  failuresCell,
  freshnessCell,
  LIVE_COLUMNS,
  orgCapLine,
  othersWords,
  outcomeSummary,
  probeCell,
  SOURCE_STATES,
  stateWords,
  SYNCED_COLUMNS,
  totalsLine,
} from "../../lib/sourceHealthWords";
import { useIdentity, useStore } from "../../lib/state";
import { administered } from "./administered";
import { ConsolidateDialog } from "./ConsolidateDialog";

// Rows a page of the org-wide list holds.
const PAGE_SIZE = 50;
// How often a shown tab reads its rows again.
const POLL_MS = 30_000;
// Namespaces a namespace admin's tab reads at a time, and refreshes on each poll.
export const NS_PAGE = 5;

const NOT_SERVED = "This server does not serve the org-wide source list yet.";
const LIVE_NOT_SERVED = "This server does not list live sources yet.";
const LIVE_WINDOW = "Sources with a live read in the last 24 hours or a breaker change in the last 7 days.";
const LIVE_EMPTY = "No live source ran in the last 24 hours or changed its breaker in the last 7 days.";
// A namespace's own list holds every live source registered in it, with no window.
const NS_LIVE_EMPTY = "No live sources in the namespaces you administer.";
const LIVE_UNREAD = "Live sources could not be read; this table may be missing rows.";
// The live columns a namespace admin's table draws: the list reads no operation, budget or
// pending spec for them.
const LIVE_FIELDS = ["name", "engine", "breaker", "opened_at", "outcomes_24h"] as const;
const RATE_UNREAD = "Upstream rates could not be read; the Rate column shows none.";
const STATES_IGNORED = "This server does not filter by state yet.";
// A state-filtered page reads a bounded number of sources: one with no match may have more.
const NONE_READ = "No matching sources among the sources this page read";
const NONE_MATCH = "No matching sources";
// The State filter's value for every state.
const ALL_STATES = "all";
const DUPLICATES_CAPTION =
  "Upstreams the org registers more than once. Consolidate… keeps one registration and retires the others into it, after a dry run of who would lose reach.";
const DUPLICATES_EMPTY = "No upstream is registered more than once.";
const LATER_REFRESH = `Rows after the first ${NS_PAGE} namespaces refresh when you open this tab again.`;

/** The caption over the synced table: the sync turns each pod that runs them runs at once, a
 *  per-pod value and not a row's; none when the server does not report it. */
function concurrencyCaption(n: number | null | undefined): string | undefined {
  if (n == null) return undefined;
  return `Up to ${n} sync ${n === 1 ? "turn" : "turns"} at once on each pod that runs sync turns.`;
}

/** A synced row as the table draws it, from either path. A cell the answer lacks is null. */
interface SyncedRow {
  namespace: string;
  name: string;
  kind: string;
  state: string | null;
  detail: string;
  /** The status badge shown in place of `detail` for a status whose tip names the remedy or
   *  the next try; null for any other status and for an older server's row. */
  badge: SyncBadge | null;
  /** The line naming the container past its bound longest; "" when none is. */
  lagging: string;
  lastSynced: string | null;
  /** When its first complete listing ended; null before one, or when the answer has none. */
  firstComplete: string | null;
  /** How far its current listing has come; null or absent when the answer has none. */
  progress: KnowledgeSourceProgress | null | undefined;
  /** Seconds since its last successful pass; null when the answer has none. */
  ageS: number | null;
  boundS: number | null;
  rate: KnowledgeSourceRate | null | undefined;
  /** Its failed items by class; null when the answer has none. */
  failed: FailedCounts | null;
  /** Whether the caller administers the row's namespace, so may re-queue its failed items. */
  canRetry: boolean;
  /** Its last probe; null before one, or when the answer has none. */
  probe: SyncProbe | null;
}

/** A live row as the table draws it, from either path. A cell the answer lacks is null. */
interface LiveRow {
  namespace: string;
  name: string;
  engine: string;
  breaker: { words: string; since: string | null } | null;
  outcomes: string | null;
}

/**
 * Health → Sources: every source's state, last sync, first complete listing, listing
 * progress, success age against its bound, rate, failed items and last probe, with the
 * totals of the caller's scope, and each live source's breaker and outcomes. An org admin on
 * its own token of the org reads the org's pages (`knowledge.source.list_org`, which checks
 * `authz.org_reach`), which a State filter narrows; anyone else, or one the server refuses,
 * reads each namespace they administer. Both refresh every 30 s while the tab is shown.
 */
export function HealthSources() {
  const { org } = useIdentity();
  // Every read, cursor and refusal is one org's: another org starts the tab over.
  return <OrgHealth key={org} org={org} />;
}

function OrgHealth({ org }: { org: string }) {
  const whoami = useStore((s) => s.whoami);
  const [refused, setRefused] = useState(false);
  // The 403 fallback stays for a refusal whoami could not foresee, such as a role removed
  // since it was read.
  const orgWide = orgWideAdmin(whoami, org) && !refused;
  const onRefused = useCallback(() => setRefused(true), []);
  return orgWide ? <OrgSources org={org} onRefused={onRefused} /> : <NamespaceSources org={org} />;
}

interface Pages {
  /** The request of the page shown: the first page's, or the `next.arguments` it followed. */
  request: OrgSourcesRequest;
  answer: OrgSourcePage | null;
  /** The last first-page read's totals, kept while paging; null before one answered them
   *  or after one could not read them. */
  totals: OrgSourceTotals | null;
  /** A failed first read or page change: the table shows the error state. */
  error: unknown;
  /** A failed refresh of shown rows: they stay, with a line. */
  stale: unknown;
  /** When the shown rows were read. */
  readAt: string;
  /** The server answered the first read without the op. */
  absent: boolean;
  page: number;
  read: (refresh: boolean) => void;
  next: (() => void) | null;
  previous: (() => void) | null;
}

/** One org-wide table's pages: the requests of the pages read so far walk Previous and
 *  Next, each the `next.arguments` of the page before. Another state filter starts over at
 *  the first page. */
function useOrgPages(
  org: string,
  rows: OrgSourcesRequest["rows"],
  onRefused: () => void,
  state: string | null = null,
): Pages {
  const first = useMemo<OrgSourcesRequest>(
    () => ({ org, rows, page_size: PAGE_SIZE, ...(state ? { states: [state] } : {}) }),
    [org, rows, state],
  );
  // The pages after the first, with the filter they were read under: another filter drops
  // them, so going back to an earlier filter starts at its first page too.
  const [later, setLater] = useState<{ state: string | null; pages: OrgSourcesRequest[] }>({ state, pages: [] });
  if (later.state !== state) setLater({ state, pages: [] });
  const pages = later.state === state ? later.pages : [];
  const request = pages.at(-1) ?? first;
  const [answer, setAnswer] = useState<OrgSourcePage | null>(null);
  const [totals, setTotals] = useState<OrgSourceTotals | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [stale, setStale] = useState<unknown>(null);
  const [readAt, setReadAt] = useState("");
  const [absent, setAbsent] = useState(false);
  // Whether a read was answered: after one, a missing op is a replica of an older build
  // during an upgrade, and reads as a failed read, not as a server without the op.
  const served = useRef(false);
  const inFlight = useRef<AbortController | null>(null);
  const refusedRef = useRef(onRefused);
  refusedRef.current = onRefused;

  const read = useCallback(
    (refresh: boolean) => {
      inFlight.current?.abort();
      const ctl = new AbortController();
      inFlight.current = ctl;
      if (!refresh) {
        setAnswer(null);
        setError(null);
      }
      listOrgSources(request, { signal: ctl.signal })
        .then((a) => {
          if (ctl.signal.aborted) return;
          served.current = true;
          setAnswer(a);
          // A first page answers the totals; one whose totals read failed clears the
          // line rather than leave an earlier read's counts. A later page keeps them.
          if (!request.cursor) setTotals(a.totals ?? null);
          setError(null);
          setStale(null);
          setReadAt(new Date().toISOString());
        })
        .catch((e: unknown) => {
          if (ctl.signal.aborted) return;
          if (e instanceof ApiError && e.status === 403) refusedRef.current();
          else if ((isOpAbsent(e) || olderRows(rows, e)) && !served.current) setAbsent(true);
          else if (refresh) setStale(e);
          else setError(e);
        });
    },
    [request, rows],
  );
  useEffect(() => {
    read(false);
    return () => inFlight.current?.abort();
  }, [read]);

  const after = answer?.next?.arguments;
  return {
    request,
    answer,
    totals,
    error,
    stale,
    readAt,
    absent,
    page: pages.length + 1,
    read,
    next: after ? () => setLater({ state, pages: [...pages, after] }) : null,
    previous: pages.length ? () => setLater({ state, pages: pages.slice(0, -1) }) : null,
  };
}

function OrgSources({ org, onRefused }: { org: string; onRefused: () => void }) {
  const [state, setState] = useState<string | null>(null);
  const synced = useOrgPages(org, "synced", onRefused, state);
  const live = useOrgPages(org, "live", onRefused);
  const duplicates = useOrgPages(org, "duplicates", onRefused);
  const [consolidating, setConsolidating] = useState<OrgDuplicateRow | null>(null);
  // A refresh reads the page shown again; a table still on its first read waits for it.
  useVisiblePoll(() => {
    if (synced.answer) synced.read(true);
    if (live.answer) live.read(true);
    if (duplicates.answer) duplicates.read(true);
  }, POLL_MS);
  if (synced.absent || live.absent) return <p className="m-0 text-sm text-text-muted">{NOT_SERVED}</p>;
  const unread = (effect: string, page: Pages) =>
    !!page.answer?.degraded?.some((note) => note.startsWith(`knowledge.source.list_org: ${effect}`));
  const liveRows = live.answer?.live ?? [];
  // An older server reads no filter: it names `states` and answers every state, and its
  // `next.arguments` drop them, so a later page's request carries none to name.
  const ignored = state !== null && (!synced.request.states || !!synced.answer?.ignored_args?.includes("states"));
  const filtered = state !== null && !ignored;
  return (
    <div className="space-y-8">
      <TableSection title="Synced sources" caption={concurrencyCaption(synced.answer?.sync_concurrency)}>
        <div className="mb-2 flex flex-wrap items-end justify-between gap-2">
          <div className="min-w-[200px]">
            <Select label="State" value={state ?? ALL_STATES} onSelect={(v) => setState(v === ALL_STATES ? null : v)}>
              <Select.Item value={ALL_STATES}>All states</Select.Item>
              {SOURCE_STATES.map((code) => (
                <Select.Item key={code} value={code}>
                  {stateWords(code)}
                </Select.Item>
              ))}
            </Select>
          </div>
          {synced.totals && <p className="m-0 text-sm">{totalsLine(synced.totals)}</p>}
        </div>
        {ignored && <Warning text={STATES_IGNORED} />}
        {unread("rate_unread", synced) && <Warning text={RATE_UNREAD} />}
        <StaleLine page={synced} what="the sources" />
        <SyncedTable
          org={org}
          rows={synced.answer?.sources.map(fromOrgRow) ?? null}
          error={synced.error}
          onRetry={() => synced.read(false)}
          onRequeued={() => synced.read(true)}
          empty={filtered ? (synced.next ? NONE_READ : NONE_MATCH) : "No document sources in this org."}
        />
        <Pager page={synced} label="synced sources" />
      </TableSection>
      <TableSection title="Live sources" caption={LIVE_WINDOW}>
        {liveRows.length > 0 && <p className="m-0 mb-2 text-sm">{orgCapLine(liveRows[0].org_cap)}</p>}
        <StaleLine page={live} what="the live sources" />
        <LiveTable
          rows={live.answer ? liveRows.map(fromOrgLive) : null}
          error={live.error}
          onRetry={() => live.read(false)}
          empty={unread("live_unread", live) ? null : LIVE_EMPTY}
          warning={unread("live_unread", live) ? LIVE_UNREAD : null}
        />
        <Pager page={live} label="live sources" />
      </TableSection>
      {!duplicates.absent && (
        <TableSection title="Duplicates" caption={DUPLICATES_CAPTION}>
          <StaleLine page={duplicates} what="the duplicates" />
          <DuplicatesTable
            rows={duplicates.answer ? (duplicates.answer.duplicates ?? []) : null}
            error={duplicates.error}
            onRetry={() => duplicates.read(false)}
            onConsolidate={setConsolidating}
          />
          <Pager page={duplicates} label="duplicates" />
        </TableSection>
      )}
      {consolidating && (
        <ConsolidateDialog
          org={org}
          row={consolidating}
          onClose={(done) => {
            setConsolidating(null);
            if (done) {
              duplicates.read(true);
              synced.read(true);
            }
          }}
        />
      )}
    </div>
  );
}

/** Whether a read of `rows` failed as a server a release behind refuses a value of `rows` it
 *  does not know, a 422 naming the field: the table it fills is one that server does not
 *  serve. Any other 422 is the table's error. */
function olderRows(rows: OrgSourcesRequest["rows"], e: unknown): boolean {
  return rows === "duplicates" && refusedField(e, ["rows"]) === "rows";
}

const fromOrgRow = (r: OrgSourcePage["sources"][number]): SyncedRow => ({
  namespace: r.namespace,
  name: r.name,
  kind: r.kind,
  state: r.state,
  detail: r.detail,
  badge:
    r.status !== undefined && badgeShown(r.status)
      ? statusBadge(r.status, {
          disabled: r.disabled,
          dependency_hold: r.dependency_hold,
          paused_until: r.rate?.paused_until ?? "",
        })
      : null,
  lagging: laggingLine({ kind: r.kind, sync: { lagging_container: r.lagging_container } }),
  lastSynced: r.last_synced_at,
  firstComplete: r.first_full_at || null,
  progress: r.progress,
  ageS: r.last_success_age_s ?? null,
  boundS: r.lag_bound_s,
  rate: r.rate,
  failed: r.failed_counts ?? null,
  canRetry: r.can_retry,
  probe: r.probe ?? null,
});

const fromOrgLive = (r: OrgSourcePage["live"][number]): LiveRow => ({
  namespace: r.namespace,
  name: r.name,
  engine: r.engine,
  breaker: breakerCell(r),
  outcomes: outcomeSummary(r.outcomes_24h),
});

/** One namespace's rows as the namespace path read them. */
interface NamespaceRead {
  sources: SyncedRow[];
  /** null where the server does not serve live sources. */
  live: LiveRow[] | null;
  /** The namespace answered a full page of live sources: more may not be shown. */
  liveCut: boolean;
  /** Its sources the totals count as failing (`failingEntry`). */
  failing: number;
  /** When they were read. */
  readAt: string;
}

function NamespaceSources({ org }: { org: string }) {
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const names = administered(whoami, mine, org);
  const [shown, setShown] = useState(NS_PAGE);
  const [reads, setReads] = useState<Record<string, NamespaceRead>>({});
  // Each namespace whose last read failed, with its error.
  const [failed, setFailed] = useState<Record<string, unknown>>({});
  // Each namespace's latest read: a newer read of a namespace (a poll, Retry, Show more)
  // aborts the one before, so a late answer never overwrites a newer one. Leaving the tab
  // aborts them all.
  const inFlight = useRef(new Map<string, AbortController>());
  useEffect(() => {
    const held = inFlight.current;
    return () => {
      for (const ctl of held.values()) ctl.abort();
    };
  }, []);

  const read = useCallback(
    (spaces: string[]) => {
      const sent = spaces.map((namespace) => {
        inFlight.current.get(namespace)?.abort();
        const ctl = new AbortController();
        inFlight.current.set(namespace, ctl);
        return readNamespace(org, namespace, ctl.signal).then((r) => ({ ...r, signal: ctl.signal }));
      });
      void Promise.all(sent).then((answers) => {
        const results = answers.filter((r) => !r.signal.aborted);
        if (!results.length) return;
        setReads((held) => {
          const next = { ...held };
          for (const r of results) if (r.read) next[r.namespace] = r.read;
          return next;
        });
        setFailed((held) => {
          const next = { ...held };
          for (const r of results) {
            if (r.read) delete next[r.namespace];
            else next[r.namespace] = r.error;
          }
          return next;
        });
      });
    },
    [org],
  );
  const visible = names.slice(0, shown);
  const visibleKey = visible.join("\n");
  // The namespaces a read was sent for: each shown one not among them is read once as it
  // appears, wherever it sorts.
  const [asked, setAsked] = useState<ReadonlySet<string>>(() => new Set());
  useEffect(() => {
    const add = (visibleKey ? visibleKey.split("\n") : []).filter((ns) => !asked.has(ns));
    if (add.length) {
      setAsked(new Set([...asked, ...add]));
      read(add);
    }
  }, [visibleKey, asked, read]);
  useVisiblePoll(() => read(names.slice(0, NS_PAGE)), POLL_MS);

  const missing = visible.filter((ns) => ns in failed);
  const pending = visible.filter((ns) => !reads[ns] && !(ns in failed)).length;
  // Nothing read at all: each table shows the error state instead of an empty one.
  const error = visible.length > 0 && visible.every((ns) => !reads[ns] && ns in failed) ? failed[missing[0]] : null;
  const sources = visible.flatMap((ns) => reads[ns]?.sources ?? []);
  // The loaded rows' totals: each comes from a namespace the caller administers.
  const totals = {
    sources: sources.length,
    failing: visible.reduce((n, ns) => n + (reads[ns]?.failing ?? 0), 0),
  };
  const liveRead = visible.map((ns) => reads[ns]?.live).filter((l) => l !== undefined);
  const liveAbsent = liveRead.length > 0 && liveRead.every((l) => l === null);
  const live = liveRead.flatMap((l) => l ?? []);
  const liveCut = visible.filter((ns) => reads[ns]?.liveCut);
  // While namespaces are still read, a table keeps the rows read so far and says so; with
  // none yet it shows its loading rows.
  const shownOrLoading = <T,>(rows: T[]) => (pending && !rows.length ? null : rows);
  const reading = pending > 0 && (
    <p className="m-0 mt-2 text-xs text-text-muted" role="status">
      {`Reading the sources of ${pending} more ${pending === 1 ? "namespace" : "namespaces"}…`}
    </p>
  );
  // The oldest read still shown of a namespace whose last read failed; none while no such
  // namespace shows rows.
  const shownAt = missing
    .map((ns) => reads[ns]?.readAt)
    .filter((at) => at !== undefined)
    .sort()[0];
  const unread = `the sources of ${missing.join(", ")}: ${humanizeError(failed[missing[0]], { bare: true, read: true })}`;
  const failure = !error && missing.length > 0 && (
    <div className="mb-2 text-xs text-text-muted" role="status">
      {shownAt ? (
        <>
          {"Showing the read from "}
          <ListTime time={shownAt} quiet />
          {`; couldn't read ${unread}`}
        </>
      ) : (
        `Couldn't read ${unread}`
      )}
      <RequestId error={failed[missing[0]]} />{" "}
      <Link component="button" type="button" size="sm" onClick={() => read(missing)}>
        Retry
      </Link>
    </div>
  );
  return (
    <div className="space-y-8">
      <TableSection title="Synced sources">
        {sources.length > 0 && <p className="m-0 mb-2 text-sm">{totalsLine(totals)}</p>}
        {failure}
        <SyncedTable
          org={org}
          rows={shownOrLoading(sources)}
          error={error}
          onRetry={() => read(visible)}
          onRequeued={(namespace) => read([namespace])}
          empty="No document sources in the namespaces you administer."
        />
        {sources.length > 0 && reading}
      </TableSection>
      <TableSection title="Live sources">
        {liveAbsent ? (
          <p className="m-0 text-sm text-text-muted">{LIVE_NOT_SERVED}</p>
        ) : (
          <>
            {liveCut.length > 0 && (
              <Warning text={`Only the first ${LIVE_SOURCES_MAX} live sources of ${liveCut.join(", ")} are shown.`} />
            )}
            <LiveTable rows={shownOrLoading(live)} error={error} onRetry={() => read(visible)} empty={NS_LIVE_EMPTY} />
            {live.length > 0 && reading}
          </>
        )}
      </TableSection>
      {names.length > shown && (
        <Button type="secondary" htmlType="button" onClick={() => setShown((n) => n + NS_PAGE)}>
          Show more
        </Button>
      )}
      {shown > NS_PAGE && names.length > NS_PAGE && <p className="m-0 text-xs text-text-muted">{LATER_REFRESH}</p>}
    </div>
  );
}

/** One namespace's synced and live rows; a failed read answers its error. A server without
 *  live sources answers `live` null. */
async function readNamespace(
  org: string,
  namespace: string,
  signal: AbortSignal | undefined,
): Promise<{ namespace: string; read?: NamespaceRead; error?: unknown }> {
  const id = { org, namespace };
  try {
    const [listed, live] = await Promise.all([
      listKnowledgeSources(id, { signal }),
      listLiveSources(id, { signal, fields: LIVE_FIELDS }).catch((e: unknown) => {
        if (isOpAbsent(e)) return null;
        throw e;
      }),
    ]);
    const read = fromNamespace(namespace, listed.sources, live?.sources ?? null);
    return { namespace, read: { ...read, readAt: new Date().toISOString() } };
  } catch (error) {
    return { namespace, error };
  }
}

// The statuses of a pass that did not fail, as the org-wide totals read them: the server's
// `PASSED_STATUSES`, which a unit test holds this set equal to.
const PASSED_STATUSES = new Set(["", "ok", "provider_removed", "upstream_budget_unavailable", "dependency_hold"]);

type NamespaceEntry = Pick<KnowledgeSource, "name" | "kind" | "sync" | "progress"> & {
  rate?: KnowledgeSourceRate | null;
};

/** Whether the totals count a namespace entry as failing, as the org-wide totals do: a
 *  source shown to every reader of its namespace, the one the server judges (`sync.health`),
 *  whose last pass failed. An older server judges none, so counts none failing. It reads the
 *  status as the list shows it, and the org-wide totals the stored one: a governance block
 *  set after the last pass shows `blocked`, which counts here and not there until the next
 *  pass. */
const failingEntry = (s: NamespaceEntry) => s.sync.health != null && !PASSED_STATUSES.has(s.sync.status);

/** A namespace's lists as the tables draw them. An older server's `knowledge.source.list`
 *  holds no state, age or bound, and `live.source.list` answers a breaker and outcomes to a
 *  namespace admin alone: a cell with none reads a dash. */
function fromNamespace(
  namespace: string,
  sources: NamespaceEntry[],
  live: LiveSourceColumns<(typeof LIVE_FIELDS)[number]>[] | null,
): Omit<NamespaceRead, "readAt"> {
  return {
    sources: sources.map((s) => ({
      namespace,
      name: s.name,
      kind: s.kind,
      state: s.sync.health ?? null,
      detail: s.sync.error,
      badge: badgeShown(s.sync.status) ? syncBadge(s.sync) : null,
      lagging: laggingLine(s),
      lastSynced: s.sync.last_synced_at || null,
      firstComplete: s.sync.first_full_at || null,
      progress: s.progress,
      ageS: s.sync.last_success_age_s ?? null,
      boundS: s.sync.lag_bound_s ?? null,
      rate: s.rate,
      failed: s.sync.failed_counts ?? null,
      // This path lists only the namespaces the caller administers.
      canRetry: true,
      probe: s.sync.probe ?? null,
    })),
    live:
      live?.map((r) => ({
        namespace,
        name: r.name,
        engine: r.engine,
        breaker: breakerLine(r),
        outcomes: r.outcomes_24h ? outcomeSummary(r.outcomes_24h) : null,
      })) ?? null,
    liveCut: (live?.length ?? 0) >= LIVE_SOURCES_MAX,
    failing: sources.filter(failingEntry).length,
  };
}

function TableSection({ title, caption, children }: { title: string; caption?: string; children: ReactNode }) {
  return (
    <section>
      <SectionHeading level={2} label={title} />
      {caption && <p className="m-0 mb-2 text-sm text-text-muted">{caption}</p>}
      {children}
    </section>
  );
}

function Warning({ text }: { text: string }) {
  return (
    <p className="m-0 mb-2 text-sm text-warn" role="status">
      {text}
    </p>
  );
}

function RequestId({ error }: { error: unknown }) {
  const id = errorRequestId(error);
  return id ? <span className="ml-1 font-mono">{`Request id ${id}.`}</span> : null;
}

/** The line over a table whose refresh failed: its rows stay, from the last good read. */
function StaleLine({ page, what }: { page: Pages; what: string }) {
  if (!page.stale || !page.answer) return null;
  return (
    <div className="mb-2 text-xs text-text-muted" role="status">
      {"Showing the read from "}
      <ListTime time={page.readAt} quiet />
      {`; couldn't refresh ${what}: ${humanizeError(page.stale, { bare: true, read: true })}`}
      <RequestId error={page.stale} />{" "}
      <Link component="button" type="button" size="sm" onClick={() => page.read(true)}>
        Retry
      </Link>
    </div>
  );
}

function Pager({ page, label }: { page: Pages; label: string }) {
  if (!page.next && !page.previous) return null;
  return (
    <nav className="mt-2 flex items-center gap-2 text-sm" aria-label={`Pages of ${label}`}>
      <Button type="secondary" htmlType="button" disabled={!page.previous} onClick={() => page.previous?.()}>
        Previous
      </Button>
      <span className="text-text-muted">{`Page ${page.page}`}</span>
      <Button type="secondary" htmlType="button" disabled={!page.next} onClick={() => page.next?.()}>
        Next
      </Button>
    </nav>
  );
}

/** Whether a row's State cell words its status as a badge and tip in place of the raw
 *  detail: the remedy statuses, and a rate limit, whose tip says when the next request goes. */
const badgeShown = (status: string) => TIP_LINE_STATUSES.has(status) || status === "rate_limited";

/** A status badge under a row's state: its words, then its tip. */
function StatusLine({ badge }: { badge: SyncBadge }) {
  return (
    <>
      <div className="text-xs break-words">{badge.text}</div>
      {badge.tip && <div className="text-xs text-text-muted break-words">{badge.tip}</div>}
    </>
  );
}

/** The last error under a row's state, as text: its first `DETAIL_CUT` characters, the rest
 *  behind Show all. */
function LastError({ text }: { text: string }) {
  if (!text) return null;
  if (text.length <= DETAIL_CUT) return <div className="text-xs text-text-muted break-words">{text}</div>;
  return (
    <div className="text-xs text-text-muted break-words">
      {`${text.slice(0, DETAIL_CUT)}…`}
      <details>
        <summary className="cursor-pointer">Show all</summary>
        {text.slice(DETAIL_CUT)}
      </details>
    </div>
  );
}

const ABSENT = "—";
const mono = (text: string) => <span className="font-mono text-xs">{text}</span>;

const RETRY_ENTRY: Record<FailureClass, string> = {
  dependency: "Dependency failures",
  item: "Item failures",
};

const itemsWord = (n: number) => (n === 1 ? "1 item" : `${n} items`);

/** A namespace admin's Retry failed on a source row: one entry per failure class with items
 *  given up, each a `sync_now` with `retry` for that class. Nothing where the row has no
 *  failed items or the caller does not administer its namespace. */
function RetryFailed({
  org,
  row,
  onRequeued,
}: {
  org: string;
  row: SyncedRow;
  onRequeued: (namespace: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const counts = row.failed;
  const classes = (["dependency", "item"] as const).filter((c) => (counts?.[c] ?? 0) > 0);
  if (!row.canRetry || !counts || !classes.length) return null;
  const label = `Retry failed items of ${row.name}`;
  const retry = async (c: FailureClass) => {
    setBusy(true);
    try {
      const out = await syncKnowledgeSourceNow({ org, namespace: row.namespace }, row.name, false, false, [c]);
      if (out.ignored_args?.includes("retry")) {
        toast(`This server does not retry by failure class yet; a plain sync of ${row.name} was requested.`, "info");
      } else {
        toast(`${itemsWord(out.requeued?.[c] ?? 0)} will be tried again in the next full sync of ${row.name}`);
      }
      onRequeued(row.namespace);
    } catch (e) {
      toastError(`Couldn't retry the failed items of ${row.name}`, e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="mt-1">
      <Dropdown modal={false}>
        <MenuTrigger disabled={busy}>
          <Button
            type="secondary"
            htmlType="button"
            aria-label={busy ? `Retrying… failed items of ${row.name}` : label}
            disabled={busy}
          >
            {busy ? "Retrying…" : "Retry failed"}
          </Button>
        </MenuTrigger>
        <Dropdown.Content align="start" aria-label={label} aria-labelledby={undefined}>
          {classes.map((c) => (
            <Dropdown.Item key={c} onSelect={() => void retry(c)}>
              {`${RETRY_ENTRY[c]} (${counts[c]})`}
            </Dropdown.Item>
          ))}
        </Dropdown.Content>
      </Dropdown>
    </div>
  );
}

function SyncedTable({
  org,
  rows,
  error,
  onRetry,
  onRequeued,
  empty,
}: {
  org: string;
  rows: SyncedRow[] | null;
  error: unknown;
  onRetry: () => void;
  onRequeued: (namespace: string) => void;
  empty: string;
}) {
  if (error) return <ListState kind="error" things="sources" error={error} onRetry={onRetry} />;
  if (rows?.length === 0) return <p className="m-0 text-sm text-text-muted">{empty}</p>;
  return (
    <Table
      aria-label="Synced sources"
      aria-busy={rows === null || undefined}
      noDataMessage={rows === null ? <TableSkeleton label="Loading the sources" /> : undefined}
      size="sm"
      headers={SYNCED_COLUMNS.map((label) => ({ label, width: label === "State" ? "160px" : undefined }))}
      rows={(rows ?? []).map((r) => ({
        id: `${r.namespace}/${r.name}`,
        items: [
          { label: mono(r.namespace) },
          { label: <span className="text-xs">{r.name}</span> },
          { label: <span className="text-xs">{kindLabel(r.kind)}</span> },
          {
            label: (
              <div className="text-xs">
                {r.state === null ? ABSENT : stateWords(r.state)}
                {r.badge ? <StatusLine badge={r.badge} /> : <LastError text={r.detail} />}
                {r.lagging && <div className="text-xs text-warn break-words">{r.lagging}</div>}
                <RetryFailed org={org} row={r} onRequeued={onRequeued} />
              </div>
            ),
            overflowMode: "wrap",
          },
          { label: r.lastSynced ? <ListTime time={r.lastSynced} quiet /> : <span className="text-xs">never</span> },
          {
            label: r.firstComplete ? (
              <ListTime time={r.firstComplete} quiet />
            ) : (
              <span className="text-xs">{ABSENT}</span>
            ),
          },
          { label: <span className="text-xs tabular-nums">{progressWords(r.progress)}</span>, overflowMode: "wrap" },
          {
            label: (
              <span className="text-xs tabular-nums">
                {freshnessCell(r.ageS, r.boundS)}
                {r.state === "behind" && <span className="text-warn"> · past its bound</span>}
              </span>
            ),
          },
          {
            label: (
              <span className="text-xs">
                <ColumnValue value={rateWords(r.rate)} />
              </span>
            ),
          },
          { label: <span className="text-xs tabular-nums">{failuresCell(r.failed)}</span>, overflowMode: "wrap" },
          { label: <ProbeCell probe={r.probe} />, overflowMode: "wrap" },
        ],
      }))}
    />
  );
}

/** A row's last probe: how it ended and why, then when. */
function ProbeCell({ probe }: { probe: SyncProbe | null }) {
  const { words, at } = probeCell(probe);
  return (
    <span className="text-xs">
      {words}
      {at && (
        <>
          {" · "}
          <ListTime time={at} quiet />
        </>
      )}
    </span>
  );
}

function LiveTable({
  rows,
  error,
  onRetry,
  empty,
  warning = null,
}: {
  rows: LiveRow[] | null;
  error: unknown;
  onRetry: () => void;
  empty: string | null;
  warning?: string | null;
}) {
  if (error) return <ListState kind="error" things="live sources" error={error} onRetry={onRetry} />;
  if (rows?.length === 0)
    return warning ? <Warning text={warning} /> : <p className="m-0 text-sm text-text-muted">{empty}</p>;
  return (
    <>
      {warning && <Warning text={warning} />}
      <Table
        aria-label="Live sources"
        aria-busy={rows === null || undefined}
        noDataMessage={rows === null ? <TableSkeleton label="Loading the live sources" /> : undefined}
        size="sm"
        headers={LIVE_COLUMNS.map((label) => ({ label }))}
        rows={(rows ?? []).map((r) => ({
          id: `${r.namespace}/${r.name}`,
          items: [
            { label: mono(r.namespace) },
            { label: <span className="text-xs">{r.name}</span> },
            { label: <span className="text-xs">{r.engine}</span> },
            {
              label: r.breaker ? (
                <span className="text-xs">
                  {r.breaker.words}
                  {r.breaker.since && (
                    <>
                      {" · since "}
                      <ListTime time={r.breaker.since} quiet />
                    </>
                  )}
                </span>
              ) : (
                ABSENT
              ),
              overflowMode: "wrap",
            },
            { label: <span className="text-xs">{r.outcomes ?? ABSENT}</span>, overflowMode: "wrap" },
          ],
        }))}
      />
    </>
  );
}

/** Health → Sources → Duplicates: each registration of an upstream the org registers more
 *  than once, how it is read, the other registrations, the reason it is kept, and
 *  Consolidate…, which keeps it and retires into it the others the caller sees and picks. */
function DuplicatesTable({
  rows,
  error,
  onRetry,
  onConsolidate,
}: {
  rows: OrgDuplicateRow[] | null;
  error: unknown;
  onRetry: () => void;
  onConsolidate: (row: OrgDuplicateRow) => void;
}) {
  if (error) return <ListState kind="error" things="duplicates" error={error} onRetry={onRetry} />;
  if (rows?.length === 0) return <p className="m-0 text-sm text-text-muted">{DUPLICATES_EMPTY}</p>;
  return (
    <Table
      aria-label="Duplicates"
      aria-busy={rows === null || undefined}
      noDataMessage={rows === null ? <TableSkeleton label="Loading the duplicates" /> : undefined}
      size="sm"
      headers={DUPLICATE_COLUMNS.map((label) => ({ label }))}
      rows={(rows ?? []).map((r) => ({
        id: `${r.namespace}/${r.name}`,
        items: [
          { label: mono(r.namespace) },
          { label: <span className="text-xs">{r.name}</span> },
          { label: <span className="text-xs">{kindLabel(r.kind)}</span> },
          { label: <span className="text-xs">{pathWord(r)}</span> },
          { label: <span className="text-xs">{othersWords(r.others, r.hidden)}</span>, overflowMode: "wrap" },
          { label: <span className="text-xs">{r.duplicate_reason || ABSENT}</span>, overflowMode: "wrap" },
          {
            label: r.others.length ? (
              <Button type="secondary" htmlType="button" onClick={() => onConsolidate(r)}>
                Consolidate…
              </Button>
            ) : (
              ABSENT
            ),
          },
        ],
      }))}
    />
  );
}
