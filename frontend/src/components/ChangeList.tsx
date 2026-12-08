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
import { Alert, ListRow, LoadingSkeleton, PageHeader } from "./ui";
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

type Read =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | { state: "answered"; first: MemoryChangesResponse; changes: MemoryChange[]; last: MemoryChangesResponse };

/**
 * The keys that changed after a record time: the count of each kind for the whole window,
 * then one row a key with its kind, when the change took effect and who wrote it. No row
 * shows a text; a key opens its memory. The coverage sentence says whether the list is whole.
 */
export function ChangeList({ since }: { since: string }) {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const [read, setRead] = useState<Read>({ state: "loading" });
  const [more, setMore] = useState<{ busy: boolean; error: string | null }>({ busy: false, error: null });
  // The read the list shows: a page of an earlier window or namespace is dropped.
  const shown = useRef(0);
  useAbortableEffect(
    async (signal, live) => {
      shown.current += 1;
      setRead({ state: "loading" });
      setMore({ busy: false, error: null });
      try {
        const first = await memoryChanges(identity, since, { signal });
        if (live()) setRead({ state: "answered", first, changes: first.changes, last: first });
      } catch (e) {
        if (live()) setRead({ state: "failed", message: humanizeError(e, { read: true }) });
      }
    },
    [identity.org, identity.namespace, since],
  );
  if (read.state === "loading") {
    return (
      <LoadingSkeleton label="Loading what changed">
        <RowSkeleton kind="memory" />
      </LoadingSkeleton>
    );
  }
  if (read.state === "failed") return <Alert role="alert" state="danger" size="small" text={read.message} />;
  const { first, changes, last } = read;
  const loadMore = async () => {
    const mine = shown.current;
    setMore({ busy: true, error: null });
    try {
      // The cursor is bound to the bounds as sent, and holds the first page's time: the
      // next page sends what the first sent, so no `until`.
      const next = await memoryChanges(identity, since, { cursor: last.next_cursor ?? undefined });
      if (shown.current !== mine) return;
      setRead({ state: "answered", first, changes: [...changes, ...next.changes], last: next });
      setMore({ busy: false, error: null });
    } catch (e) {
      if (shown.current === mine) setMore({ busy: false, error: humanizeError(e, { read: true }) });
    }
  };
  return (
    <div data-testid="change-list">
      <div className="mb-2 flex flex-wrap items-center gap-2 text-sm">
        {KINDS.map(({ kind, state }) => (
          <Badge key={kind} size="sm" state={state} text={`${kind} ${(first.counts[kind] ?? 0).toLocaleString()}`} />
        ))}
      </div>
      <div className="mb-3 flex flex-wrap items-center gap-2 text-sm" data-testid="change-list-coverage">
        <Badge
          size="sm"
          state={last.coverage.complete ? "success" : "warning"}
          text={last.coverage.complete ? "complete" : "incomplete"}
        />
        <span className="text-text-muted">{last.coverage.summary}</span>
      </div>
      {changes.length === 0 && !last.next_cursor && (
        <p className="text-sm text-text-muted">No key changed in this namespace after that time.</p>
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
