import { type ReactNode, useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import {
  listNamesReplaced,
  type NamesReplaced,
  type NamesReplacedEntry,
  type NamesReplacedPage,
} from "../../api/namesReplaced";
import { TableSkeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { useAbortableEffect } from "../../lib/hooks";
import { useIdentity, useStore } from "../../lib/state";
import * as U from "../../lib/upstream";

/** One replaced or set-aside decision and the memories that name what it was about. */
interface Group {
  decision: NamesReplaced;
  entries: NamesReplacedEntry[];
}

function groupsOf(entries: NamesReplacedEntry[]): Group[] {
  const groups = new Map<string, Group>();
  for (const e of entries) {
    const g = groups.get(e.replaced.memory_id);
    if (g) g.entries.push(e);
    else groups.set(e.replaced.memory_id, { decision: e.replaced, entries: [e] });
  }
  return [...groups.values()];
}

const openTarget = (e: NamesReplacedEntry) => `open:${JSON.stringify([e.ref, "names", e.replaced.memory_key])}`;
const groupTarget = (g: Group) => `group:${JSON.stringify(["names", g.decision.memory_id])}`;

/** The list's own read while `on`, so neither list of the tab waits for the other or fails
 *  with it. A save or a delete elsewhere (the drawer) reads it again, and when that read
 *  fails the list stays. `none`: it is whole and holds no memory. */
export function useNamesReplaced({ org, namespace }: { org: string; namespace: string }, on: boolean) {
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const [page, setPage] = useState<NamesReplacedPage | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      if (!on) return;
      listNamesReplaced({ org, namespace }, { signal })
        .then((r) => {
          if (!live()) return;
          if (r.failed) setError(U.NAMES_NOT_READ);
          else {
            setError(null);
            setPage(r);
          }
        })
        .catch((e: unknown) => {
          if (live()) setError(e);
        });
    },
    [org, namespace, on, reads, memoriesVersion],
  );
  return {
    page,
    error,
    none: error === null && page !== null && page.entries.length === 0 && !page.cut && !page.unknownKind,
    retried: reads > 0,
    retry: () => {
      setPage(null);
      setError(null);
      setReads((n) => n + 1);
    },
  };
}

/**
 * The Upstream changes tab's second list: the memories that name something a replaced or
 * set-aside decision was about, one group per decision. A row only opens its memory: Still
 * true signs a text, and the drawer is what shows it. `focus` moves the focus within the tab.
 */
export function NamesReplacedList({
  read: { page, error, retry, retried },
  focus,
}: {
  read: ReturnType<typeof useNamesReplaced>;
  focus: (target: string) => void;
}) {
  const { namespace } = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const drawerOpen = useStore((s) => s.inspectedMemoryKey !== null);
  // The row whose memory the drawer shows, and its place in the list.
  const opened = useRef<{ row: string; group: string; groupAt: number; rowAt: number } | null>(null);
  const groups = groupsOf(page?.entries ?? []);
  const region = useRef<HTMLElement>(null);
  const content = (children: ReactNode) => (
    <section aria-label="Memories about earlier decisions" tabIndex={-1} ref={region} className="space-y-4">
      {children}
    </section>
  );
  const checkAgain = () => {
    region.current?.focus({ preventScroll: true });
    retry();
  };

  // The drawer gives the focus back to the button that opened it. Where that row has left,
  // nothing holds the focus, and the next row takes it.
  useEffect(() => {
    const at = opened.current;
    if (!at || drawerOpen || groups.some((g) => g.entries.some((e) => openTarget(e) === at.row))) return;
    opened.current = null;
    if (document.activeElement !== document.body) return;
    const group = groups.find((g) => groupTarget(g) === at.group);
    const next = group?.entries[at.rowAt];
    const heading = group ?? groups[Math.min(at.groupAt, groups.length - 1)];
    focus(next ? openTarget(next) : heading ? groupTarget(heading) : "empty");
  });

  if (page === null || (error !== null && groups.length === 0))
    return content(
      error === null ? (
        <TableSkeleton label={U.NAMES_LOADING} />
      ) : (
        <ListState kind="error" things={U.NAMES_THINGS} error={error} onRetry={checkAgain} />
      ),
    );
  if (page.unknownKind) return content(<p className="m-0 text-sm text-text-muted">{U.UNKNOWN_KIND}</p>);
  if (groups.length === 0) {
    if (!page.cut)
      return retried
        ? content(
            <p role="status" className="m-0 text-sm text-text-muted">
              No matches for earlier decisions.
            </p>,
          )
        : null;
    return content(
      <div className="flex flex-wrap items-center gap-2">
        <p role="status" className="m-0 max-w-2xl text-sm text-text-muted">
          {U.NAMES_CUT_SHORT}
        </p>
        <Button type="secondary" htmlType="button" onClick={checkAgain}>
          Check again
        </Button>
      </div>,
    );
  }
  return content(
    <>
      <p className="m-0 max-w-2xl text-sm text-text-muted">
        {U.NAMES_INTRO} <strong>Still true</strong>.
      </p>
      {groups.map((g, groupAt) => (
        <section
          key={g.decision.memory_id}
          aria-labelledby={`names-${groupAt}`}
          className="space-y-3 rounded-md border border-border p-3"
        >
          <h2
            id={`names-${groupAt}`}
            tabIndex={-1}
            data-focus-target={groupTarget(g)}
            className="m-0 text-sm font-medium [overflow-wrap:anywhere]"
          >
            <Link
              component="button"
              type="button"
              size="sm"
              onClick={() =>
                inspect(g.decision.memory_key, {
                  namespace: g.decision.namespace,
                  exact: true,
                  memoryId: g.decision.memory_id,
                  agent: g.decision.agent,
                  userId: g.decision.user_id,
                  sessionId: g.decision.session_id,
                })
              }
            >
              {U.memoryLabel(g.decision.memory_key, g.decision.memory_id)}
            </Link>
            {U.nameIt(g.entries.length, page.cut)}
          </h2>
          <ul className="m-0 list-none space-y-2 p-0">
            {g.entries.map((e, rowAt) => (
              <li key={e.ref} className="flex flex-wrap items-center gap-2 text-sm">
                <span className="font-mono [overflow-wrap:anywhere]">{U.memoryLabel(e.target_key, e.ref)}</span>
                <span className="text-text-muted">{U.rowWriter(e.agent, e.user_id)}</span>
                <span className="[overflow-wrap:anywhere]">
                  Mentions <code className="font-mono">{e.replaced.name}</code>. The {U.aboutChanged(e.replaced)}.
                </span>
                <Button
                  type="secondary"
                  htmlType="button"
                  aria-label={U.rowNames.open(U.memoryLabel(e.target_key, e.ref))}
                  data-focus-target={openTarget(e)}
                  onClick={() => {
                    opened.current = { row: openTarget(e), group: groupTarget(g), groupAt, rowAt };
                    inspect(e.target_key, {
                      namespace,
                      exact: true,
                      memoryId: e.ref,
                      agent: e.agent,
                      userId: e.user_id,
                      sessionId: e.session_id,
                    });
                  }}
                >
                  {U.OPEN}
                </Button>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </>,
  );
}
