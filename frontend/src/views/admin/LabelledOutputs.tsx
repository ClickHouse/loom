import { useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Select } from "@clickhouse/click-ui/Select";
import type { WorklistEntry } from "../../api/assistant";
import {
  LISTS_DAYS,
  labelledList,
  labelledWaiting,
  listsSince,
  type DeclaredRow,
  type DisclosureRow,
  type ExternalCount,
  type LabelledCount,
  type LabelledNamespace,
  type LabelledRow,
  type LabelledView,
} from "../../api/labels";
import { PageLink } from "../../components/PageLink";
import { TableSkeleton } from "../../components/Skeleton";
import { toastError } from "../../components/Toast";
import { BusyButton } from "../../components/ui/BusyButton";
import { DegradedNotes } from "../../components/ui/DegradedNotes";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { DeclassifyDialog, type DeclassifySelection } from "../../flows/DeclassifyDialog";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { lapseWords, unreadableCited, unreadableLabels } from "../../lib/labelWords";
import { canSeeReads } from "../../lib/namespaceUpdate";
import { isOpAbsent } from "../../lib/opAbsent";
import { useIdentity, useStore } from "../../lib/state";

/** The lists, each read for one namespace: a label namespace's for the first two, a
 *  target's for the others. */
type Segment = "rows" | "removal_lapsed" | "declared_complete" | "external_content" | "disclosures";
const SEGMENTS: { value: Segment; label: string }[] = [
  { value: "rows", label: "Rows" },
  { value: "removal_lapsed", label: "Removal lapsed" },
  { value: "declared_complete", label: "Declared complete" },
  { value: "external_content", label: "External content" },
  { value: "disclosures", label: "Disclosures" },
];
const BY_LABEL = (s: Segment) => s === "rows" || s === "removal_lapsed";

export const NO_ROLE = "You hold no declassify role. An org admin grants it in Namespace settings → Governance.";
export const NO_TARGET = "You administer no namespace and hold no target's declassify role.";
export const NOTHING_WAITS = "Nothing waits for your review here.";

const runName = (run: string) => (run ? `run ${run}` : "no run");

/** The Audit log's Reads tab filtered by `run`, opened on the rail's namespace. */
function RunReads({ run }: { run: string }) {
  const { namespace } = useIdentity();
  return (
    <PageLink view="admin:activity" query={{ tab: "reads", run_id: run }} namespace={namespace} mono={false}>
      Reads of this run
    </PageLink>
  );
}

/** The targets the caller answers for: the answer's, then the namespaces it administers
 *  that the answer lacks (a namespace that holds only external content has no shadow and
 *  sets no review, so the answer names it only when the page is opened on it). */
export function targetEntries(names: readonly LabelledNamespace[], adminOf: readonly string[]): LabelledNamespace[] {
  const listed = names.filter((n) => n.role !== "declassify");
  const known = new Set(listed.map((n) => n.namespace));
  const more = adminOf
    .filter((ns) => !known.has(ns))
    .map((namespace): LabelledNamespace => ({ namespace, role: "target_admin", pending: null }));
  return [...listed, ...more].sort((a, b) => a.namespace.localeCompare(b.namespace));
}

/**
 * Labelled outputs: the rows a run derived that stay hidden behind the namespaces it read,
 * for the caller who holds the declassify role of one of them, and the writes of a target
 * it answers for. One read of the namespaces it reviews on open, the labelled outputs that
 * wait for its review when its whoami says it has some, then one list a segment and a
 * namespace at a time. A row the caller does not read in full shows no title. Declassify
 * opens the dry run of a row, a run, or a run's Declared complete writes (Mark reviewed).
 */
export function LabelledOutputsPanel() {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const declassifies = whoami?.declassifies === true;
  const scope = { org: identity.org, namespace: identity.namespace };
  const [names, setNames] = useState<LabelledNamespace[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [waiting, setWaiting] = useState<WorklistEntry[] | null>(null);
  const [segment, setSegment] = useState<Segment>("rows");
  // Each segment's own pick, so a name never carries over into another meaning.
  const [picks, setPicks] = useState<Partial<Record<Segment, string>>>({});
  const [dialog, setDialog] = useState<DeclassifySelection | null>(null);
  // Bumped by a confirm: the lists and the waiting items read again.
  const [reads, setReads] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      labelledList(scope, "namespaces", { signal }).then(
        (a) => live() && setNames(a.namespaces),
        (e: unknown) => live() && setError(e),
      );
    },
    [identity.org, identity.namespace, reads],
  );
  useAbortableEffect(
    (signal, live) => {
      if (!declassifies) return;
      labelledWaiting(scope, signal).then(
        (entries) => live() && setWaiting(entries),
        () => live() && setWaiting([]),
      );
    },
    [identity.org, identity.namespace, declassifies, reads],
  );

  const labels = useMemo(() => (names ?? []).filter((n) => n.role === "declassify"), [names]);
  const adminOf = useMemo(
    () => (mine ?? []).filter((m) => m.role === "admin" && m.status === "active").map((m) => m.namespace),
    [mine],
  );
  const targets = useMemo(() => targetEntries(names ?? [], adminOf), [names, adminOf]);
  // A run's reads link only for a caller the Audit log shows its Reads tab.
  const seesReads = canSeeReads(whoami, mine);

  if (error)
    return isOpAbsent(error) ? (
      <p className="m-0 text-sm text-text-muted">This server does not list labelled outputs yet.</p>
    ) : (
      <ListState kind="error" things="labelled outputs" error={error} onRetry={() => setReads((n) => n + 1)} />
    );
  if (names === null) return <TableSkeleton label="Loading labelled outputs" />;

  const byLabel = BY_LABEL(segment);
  const entries = byLabel ? labels : targets;
  const picked = picks[segment] ?? entries[0]?.namespace ?? "";
  const entry = entries.find((e) => e.namespace === picked);
  const reviewOn = (target: string) => targets.some((t) => t.namespace === target && t.pending !== null);
  return (
    <div className="space-y-5">
      <p className="m-0 max-w-2xl text-sm text-text-muted">
        Rows an agent derived from namespaces a reader of their target may not read stay hidden from that reader until a
        holder of each namespace's declassify role declassifies them. Each declassify shows its dry run first.
      </p>
      {declassifies && (
        <section aria-labelledby="labelled-waiting" className="space-y-2">
          <h3 id="labelled-waiting" className="m-0 text-sm font-semibold">
            Waiting for review
          </h3>
          {waiting === null ? (
            <TableSkeleton label="Loading what waits for review" />
          ) : waiting.length === 0 ? (
            <p className="m-0 text-sm text-text-muted">{NOTHING_WAITS}</p>
          ) : (
            <ul className="m-0 list-none space-y-1 p-0 text-sm">
              {waiting.map((w) => {
                const declared = w.target_kind === "declared_complete";
                return (
                  <li key={`${w.target_kind}/${w.target_key}/${w.ref}`} className="flex flex-wrap items-center gap-x-2">
                    <Button
                      type="empty"
                      htmlType="button"
                      onClick={() =>
                        setDialog(
                          declared
                            ? { target: w.target_key, drop: [], run: w.ref, reviewed: true }
                            : { target: w.target_key, drop: [identity.namespace], run: w.ref },
                        )
                      }
                    >
                      {runName(w.ref)}
                    </Button>
                    <span className="font-mono">{w.target_key}</span>
                    <span className="text-text-muted">{declared ? "declared complete" : "labelled rows"}</span>
                    <span className="text-text-muted">
                      waiting since <ListTime time={w.waiting_since} quiet />
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      )}
      <ButtonGroup
        aria-label="Labelled outputs"
        options={SEGMENTS}
        selected={segment}
        onClick={(v) => setSegment(v as Segment)}
      />
      {entries.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">{byLabel ? NO_ROLE : NO_TARGET}</p>
      ) : (
        <>
          <Select
            label={byLabel ? "Label namespace" : "Target namespace"}
            orientation="horizontal"
            value={picked}
            onSelect={(v) => setPicks((held) => ({ ...held, [segment]: v }))}
            className="w-80"
          >
            {entries.map((e) => (
              <Select.Item key={e.namespace} value={e.namespace}>
                {e.pending ? `${e.namespace} (${fmtInt(e.pending)} waiting)` : e.namespace}
              </Select.Item>
            ))}
          </Select>
          <SegmentList
            key={`${segment}/${picked}/${reads}`}
            org={identity.org}
            view={segment}
            namespace={picked}
            targetAdmin={entry?.role === "target_admin"}
            seesReads={seesReads}
            reviewOn={reviewOn}
            onDeclassify={setDialog}
          />
        </>
      )}
      {dialog && (
        <DeclassifyDialog
          org={identity.org}
          selection={dialog}
          onClose={() => setDialog(null)}
          onDone={() => setReads((n) => n + 1)}
        />
      )}
    </div>
  );
}

/** One segment's list for one namespace, a page at a time; a target admin's target lists
 *  first how many of its rows the caller does not read. */
function SegmentList({
  org,
  view,
  namespace,
  targetAdmin,
  seesReads,
  reviewOn,
  onDeclassify,
}: {
  org: string;
  view: Segment;
  namespace: string;
  targetAdmin: boolean;
  seesReads: boolean;
  reviewOn: (target: string) => boolean;
  onDeclassify: (s: DeclassifySelection) => void;
}) {
  const [rows, setRows] = useState<LabelledRow[]>([]);
  const [declared, setDeclared] = useState<DeclaredRow[]>([]);
  const [external, setExternal] = useState<ExternalCount[]>([]);
  const [disclosures, setDisclosures] = useState<DisclosureRow[]>([]);
  const [degraded, setDegraded] = useState<string[]>([]);
  const [counts, setCounts] = useState<LabelledCount | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [more, setMore] = useState(false);
  // An external content group opened: its writer's writes that day.
  const [drill, setDrill] = useState<ExternalCount | null>(null);
  const [tries, setTries] = useState(0);
  // A declared list's window, taken once: every page of it is bound to the same one.
  const [since] = useState(() => (BY_LABEL(view) ? undefined : listsSince()));
  const mounted = useMounted();
  const scope = { org, namespace };
  const byLabel = BY_LABEL(view);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      const drilled = view === "external_content" && drill !== null;
      labelledList(scope, view as LabelledView, {
        signal,
        since,
        ...(drilled ? { writer: drill.writer, day: drill.day } : {}),
      }).then(
        (a) => {
          if (!live()) return;
          setRows(a.rows);
          setDeclared(a.declared);
          setExternal(a.external);
          setDisclosures(a.disclosures);
          setDegraded(a.degraded);
          setCursor(a.next_cursor);
          setLoaded(true);
        },
        (e: unknown) => live() && setError(e),
      );
      if (!byLabel && targetAdmin && drill === null && view !== "disclosures")
        labelledList(scope, "target_counts", { signal }).then(
          (a) => live() && setCounts(a.counts[0] ?? null),
          () => {},
        );
    },
    [drill, tries],
  );

  const loadMore = async () => {
    if (!cursor || more) return;
    setMore(true);
    try {
      const a = await labelledList(scope, view as LabelledView, {
        since,
        cursor,
        ...(drill ? { writer: drill.writer, day: drill.day } : {}),
      });
      if (!mounted.current) return;
      setRows((held) => [...held, ...a.rows]);
      setDeclared((held) => [...held, ...a.declared]);
      setDisclosures((held) => [...held, ...a.disclosures]);
      setDegraded((held) => [...held, ...a.degraded]);
      setCursor(a.next_cursor);
    } catch (e) {
      if (mounted.current) toastError("Couldn't load more rows", e, { read: true });
    } finally {
      if (mounted.current) setMore(false);
    }
  };

  if (error)
    return <ListState kind="error" things="labelled outputs" error={error} onRetry={() => setTries((n) => n + 1)} />;
  if (!loaded) return <TableSkeleton label="Loading labelled outputs" />;
  const countLine = counts && (counts.unreadable_rows > 0 || counts.lapsed_rows > 0) && (
    <p className="m-0 text-sm text-text-muted">
      {fmtInt(counts.unreadable_rows)} rows of {namespace} carry a label you cannot read; {fmtInt(counts.lapsed_rows)}{" "}
      carry a removal that lapsed.
    </p>
  );
  const page = cursor && (
    <BusyButton type="secondary" htmlType="button" busy={more} onClick={() => void loadMore()}>
      Load more
    </BusyButton>
  );

  if (byLabel)
    return rows.length === 0 ? (
      <p className="m-0 text-sm text-text-muted">
        {view === "rows"
          ? `No labelled row names ${namespace} in a target you read.`
          : `No row of a target you read carries a lapsed removal of ${namespace}.`}
      </p>
    ) : (
      <div className="space-y-2">
        <ul className="m-0 list-none space-y-3 p-0" aria-label="Labelled rows">
          {rows.map((r) => (
            <li key={`${r.kind}/${r.target}/${r.id}`} className="space-y-1 text-sm">
              <div className="flex flex-wrap items-center gap-x-2">
                <span className={r.title === null ? "text-text-muted" : "break-words"}>
                  {r.title ?? unreadableLabels(r.unreadable_namespaces)}
                </span>
                <span className="font-mono text-xs text-text-muted">{r.target}</span>
                <span className="text-xs text-text-muted">{runName(r.run)}</span>
                {seesReads && r.run !== "" && <RunReads run={r.run} />}
                <ListTime time={r.written_at} quiet />
                <Button
                  type="secondary"
                  htmlType="button"
                  onClick={() =>
                    onDeclassify({ target: r.target, drop: [namespace], items: [{ kind: r.kind, id: r.id }] })
                  }
                >
                  Declassify
                </Button>
              </div>
              {r.lapsed.length > 0 && (
                <p className="m-0 text-xs text-text-muted">
                  Removal lapsed: {r.lapsed.map((l) => `${l.namespace} (${lapseWords(l.reason)})`).join(", ")}
                </p>
              )}
              {(r.derived_from.length > 0 || r.derived_from_unreadable > 0) && (
                <ul className="m-0 list-none space-y-0.5 pl-4 text-xs" aria-label="Derived from">
                  {r.derived_from.map((d) => (
                    <li key={`${d.kind}/${d.namespace}/${d.id}`}>
                      <PageLink
                        view={d.kind === "memory" ? "memories" : "knowledge"}
                        query={d.kind === "memory" ? { memory: d.id } : { doc: d.id }}
                        namespace={d.namespace}
                        mono={false}
                      >
                        {d.title}
                      </PageLink>
                    </li>
                  ))}
                  {r.derived_from_unreadable > 0 && (
                    <li className="text-text-muted">{unreadableCited(r.derived_from_unreadable)}</li>
                  )}
                </ul>
              )}
            </li>
          ))}
        </ul>
        {page}
      </div>
    );

  if (view === "disclosures")
    return (
      <div className="space-y-2">
        <DegradedNotes notes={degraded} />
        {disclosures.length === 0 ? (
          <p className="m-0 text-sm text-text-muted">
            No disclosure published to {namespace} in the last {LISTS_DAYS} days.
          </p>
        ) : (
          <ul className="m-0 list-none space-y-3 p-0" aria-label="Disclosures">
            {disclosures.map((d) => (
              <li key={`${d.memory_id}/${d.disclosed_at}`} className="space-y-1 text-sm">
                <div className="flex flex-wrap items-center gap-x-2">
                  <span className="font-mono text-xs break-all">{d.memory_id}</span>
                  <span className="text-xs text-text-muted">published by {d.person}</span>
                  <ListTime time={d.disclosed_at} quiet />
                </div>
                <DisclosedItems row={d} />
              </li>
            ))}
          </ul>
        )}
        {page}
      </div>
    );

  if (view === "external_content" && drill === null)
    return (
      <div className="space-y-2">
        {countLine}
        {external.length === 0 ? (
          <p className="m-0 text-sm text-text-muted">
            No External content writes into {namespace} in the last {LISTS_DAYS} days.
          </p>
        ) : (
          <ul className="m-0 list-none space-y-1 p-0 text-sm" aria-label="External content">
            {external.map((g) => (
              <li key={`${g.writer}/${g.day}`} className="flex flex-wrap items-center gap-x-2">
                <Button type="empty" htmlType="button" onClick={() => setDrill(g)}>
                  {`${g.writer} · ${g.day} · ${fmtInt(g.writes)} writes`}
                </Button>
              </li>
            ))}
          </ul>
        )}
      </div>
    );

  return (
    <div className="space-y-2">
      {countLine}
      {drill && (
        <Button type="empty" htmlType="button" onClick={() => setDrill(null)}>
          Back to every writer
        </Button>
      )}
      {declared.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">
          No {view === "declared_complete" ? "Declared complete" : "External content"} writes into {namespace} in the
          last {LISTS_DAYS} days.
        </p>
      ) : (
        <ul className="m-0 list-none space-y-2 p-0" aria-label="Declared writes">
          {declared.map((d) => (
            <li key={`${d.kind}/${d.id}/${d.written_at}`} className="flex flex-wrap items-center gap-x-2 text-sm">
              <span className={d.title === null ? "text-text-muted" : "break-words"}>
                {d.title ?? "A row you cannot read"}
              </span>
              <span className="text-xs text-text-muted">{d.writer}</span>
              <span className="text-xs text-text-muted">{runName(d.run)}</span>
              {seesReads && d.run !== "" && <RunReads run={d.run} />}
              <ListTime time={d.written_at} quiet />
              {(d.excluded_namespaces.length > 0 || d.excluded_unreadable > 0) && (
                <span className="text-xs text-text-muted">
                  Other namespaces:{" "}
                  {[
                    ...d.excluded_namespaces,
                    ...(d.excluded_unreadable ? [`${d.excluded_unreadable} you cannot read`] : []),
                  ].join(", ")}
                </span>
              )}
              {d.declassifiable.length > 0 && (
                <Button
                  type="secondary"
                  htmlType="button"
                  onClick={() =>
                    onDeclassify({
                      target: namespace,
                      drop: d.declassifiable,
                      items: [{ kind: d.kind, id: d.id }],
                    })
                  }
                >
                  Declassify
                </Button>
              )}
              {view === "declared_complete" && reviewOn(namespace) && (
                <Button
                  type="empty"
                  htmlType="button"
                  onClick={() => onDeclassify({ target: namespace, drop: [], run: d.run, reviewed: true })}
                >
                  Mark reviewed
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
      {page}
    </div>
  );
}

/** What a disclosure published: each item by title for a viewer every item's list admits,
 *  else how many items came from each source, never an item's name. Items whose source the
 *  server cannot name (erased, no longer served, from a source no longer registered, or
 *  unread) come under ''. */
export function DisclosedItems({ row }: { row: DisclosureRow }) {
  if (row.items !== null)
    return (
      <ul className="m-0 list-none space-y-0.5 pl-4 text-xs" aria-label="Items published">
        {row.items.map((i) => (
          <li key={i.id} className="break-words">
            {i.title || i.id}
          </li>
        ))}
      </ul>
    );
  return (
    <p className="m-0 pl-4 text-xs text-text-muted">
      {row.sources
        .map((s) => {
          const items = `${fmtInt(s.count)} item${s.count === 1 ? "" : "s"}`;
          return s.source ? `${items} from ${s.source}` : `${items} whose source cannot be named`;
        })
        .join(", ")}
    </p>
  );
}
