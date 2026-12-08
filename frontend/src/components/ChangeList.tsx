import { useRef, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { memoryChanges, type MemoryChange, type MemoryChangeKind, type MemoryChangesResponse } from "../api";
import { PageContainer } from "../layout/PageContainer";
import { humanizeError } from "../lib/errorWords";
import { displayAgent } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { setViewParam, useIdentity, useStore } from "../lib/state";
import { MemoryTabs } from "./MemoryTabs";
import { ScopeBadge } from "./ScopeBadge";
import { Alert, Chip, ListRow, LoadingSkeleton, PageHeader } from "./ui";
import { BusyButton } from "./ui/BusyButton";
import { RowSkeleton } from "./Skeleton";

/** The address key that names the record time a change list opens after. */
export const CHANGED_SINCE = "changed_since";

/** Open the change list after `since`, or with null go back to the list. */
export function showChangedSince(since: string | null): void {
  setViewParam(CHANGED_SINCE, since);
  // The address moved without a navigation: each reader reads it again.
  useStore.setState((s) => ({ pastTimeSeq: s.pastTimeSeq + 1 }));
}

const KINDS: { kind: MemoryChangeKind; state: BadgeState }[] = [
  { kind: "added", state: "success" },
  { kind: "revised", state: "info" },
  { kind: "retired", state: "warning" },
  { kind: "deleted", state: "danger" },
  { kind: "restored", state: "success" },
];

/** A change list with no `coverage` is from a server that did not read the window: it is
 *  an error, never shown as what changed. */
const NOT_ANSWERED =
  "The server did not say what the list of changes covers: its answer carries no coverage. Nothing is shown; try again.";

type Read =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | { state: "answered"; changes: MemoryChange[]; last: MemoryChangesResponse };

/**
 * The keys that changed after a record time: the count of each kind for the whole window,
 * as chips that keep the rows to the kinds pressed, then one row a key with its kind, when
 * the change took effect and who wrote it. No row shows a text; a key opens its memory with
 * the change's two versions ticked for a comparison. The coverage sentence says whether the
 * list is whole.
 */
export function ChangeList({ since }: { since: string }) {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const [read, setRead] = useState<Read>({ state: "loading" });
  const [more, setMore] = useState<{ busy: boolean; error: string | null }>({ busy: false, error: null });
  // The kinds the rows are kept to; none keeps every kind. The counts are never narrowed.
  const [kinds, setKinds] = useState<MemoryChangeKind[]>([]);
  const asked = kinds.length ? { kinds } : {};
  // The counts of the first page of a window, kept while a pressed chip reads the rows again.
  const [counted, setCounted] = useState<{ of: string; counts: MemoryChangesResponse["counts"] } | null>(null);
  const windowRead = `${identity.org}/${identity.namespace}/${since}`;
  // The read the list shows: a page of an earlier window, namespace or choice of kinds is dropped.
  const shown = useRef(0);
  useAbortableEffect(
    async (signal, live) => {
      shown.current += 1;
      setRead({ state: "loading" });
      setMore({ busy: false, error: null });
      try {
        const first = await memoryChanges(identity, since, { ...asked, signal });
        if (!live()) return;
        if (!first.coverage) {
          setRead({ state: "failed", message: NOT_ANSWERED });
          return;
        }
        setCounted({ of: windowRead, counts: first.counts });
        setRead({ state: "answered", changes: first.changes, last: first });
      } catch (e) {
        if (live()) setRead({ state: "failed", message: humanizeError(e, { read: true }) });
      }
    },
    [identity.org, identity.namespace, since, kinds.join(",")],
  );
  if (read.state === "failed") return <Alert role="alert" state="danger" size="small" text={read.message} />;
  const counts = counted?.of === windowRead ? counted.counts : null;
  const chips = counts && (
    <fieldset className="mb-2 flex flex-wrap items-center gap-2 text-sm">
      <legend className="sr-only">Kinds of change shown</legend>
      {KINDS.map(({ kind }) => (
        <Chip
          key={kind}
          label={`${kind} ${(counts[kind] ?? 0).toLocaleString()}`}
          selected={kinds.includes(kind)}
          onClick={() => setKinds((cur) => (cur.includes(kind) ? cur.filter((k) => k !== kind) : [...cur, kind]))}
        />
      ))}
    </fieldset>
  );
  if (read.state === "loading") {
    return (
      <div data-testid="change-list-loading">
        {chips}
        <LoadingSkeleton label="Loading what changed">
          <RowSkeleton kind="memory" />
        </LoadingSkeleton>
      </div>
    );
  }
  const { changes, last } = read;
  const loadMore = async () => {
    const mine = shown.current;
    setMore({ busy: true, error: null });
    try {
      // The cursor is bound to the bounds and the kinds as sent, and holds the first
      // page's time: the next page sends what the first sent, so no `until`.
      const next = await memoryChanges(identity, since, { ...asked, cursor: last.next_cursor ?? undefined });
      if (shown.current !== mine) return;
      if (!next.coverage) {
        setMore({ busy: false, error: NOT_ANSWERED });
        return;
      }
      setRead({ state: "answered", changes: [...changes, ...next.changes], last: next });
      setMore({ busy: false, error: null });
    } catch (e) {
      if (shown.current === mine) setMore({ busy: false, error: humanizeError(e, { read: true }) });
    }
  };
  return (
    <div data-testid="change-list">
      {chips}
      <div className="mb-3 flex flex-wrap items-center gap-2 text-sm" data-testid="change-list-coverage">
        <Badge
          size="sm"
          state={last.coverage.complete ? "success" : "warning"}
          text={last.coverage.complete ? "complete" : "incomplete"}
        />
        <span className="text-text-muted">{last.coverage.summary}</span>
      </div>
      {changes.length === 0 && !last.next_cursor && (
        <p className="text-sm text-text-muted">
          {kinds.length
            ? "No key changed in one of the chosen ways in this namespace after that time."
            : "No key changed in this namespace after that time."}
        </p>
      )}
      <div className="space-y-2">
        {changes.map((c) => (
          <ListRow key={`${c.agent}/${c.user_id}/${c.session_id}/${c.memory_key}`}>
            <div className="flex flex-wrap items-center gap-2">
              <Badge size="sm" state={KINDS.find((k) => k.kind === c.kind)?.state ?? "neutral"} text={c.kind} />
              <Button
                type="empty"
                htmlType="button"
                className="list-row-control"
                onClick={() =>
                  inspect(c.memory_key, {
                    agent: c.agent,
                    userId: c.user_id,
                    sessionId: c.session_id,
                    namespace: identity.namespace,
                    exact: true,
                    // A key with no version before the window has nothing to compare.
                    ...(c.version_before_text
                      ? { versions: [c.version_before_text, c.version_after_text] as [string, string] }
                      : {}),
                  })
                }
              >
                {c.memory_key}
              </Button>
              <span className="text-xs text-text-muted">
                {`${c.changed_at}${c.actor ? ` · ${c.actor}` : ""}${c.agent ? ` · ${displayAgent(c.agent)}` : ""}`}
              </span>
            </div>
          </ListRow>
        ))}
      </div>
      {more.error && <Alert role="alert" state="danger" size="small" className="mt-3" text={more.error} />}
      {last.next_cursor && (
        <div className="mt-4">
          <BusyButton type="secondary" htmlType="button" busy={more.busy} onClick={() => void loadMore()}>
            Load more
          </BusyButton>
        </div>
      )}
    </div>
  );
}

/** The Memories page as a change list: what changed in the namespace after `since`. */
export function MemoriesChanged({ since }: { since: string }) {
  const identity = useIdentity();
  return (
    <PageContainer className="pb-24">
      <PageHeader title="Memories" description={`The keys that changed after ${since}, without their text.`}>
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      <MemoryTabs active="memories" />
      <div className="mb-3">
        <Button type="secondary" htmlType="button" onClick={() => showChangedSince(null)}>
          Back to the list
        </Button>
      </div>
      <ChangeList since={since} />
    </PageContainer>
  );
}
