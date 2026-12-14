import { useEffect, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Title } from "@clickhouse/click-ui/Title";
import { Link } from "@clickhouse/click-ui/Link";
import { getMemoryById, type MemoryDetail } from "../api";
import { linkEdge, type RowRef, type UpstreamChange } from "../api/upstream";
import * as U from "../lib/upstream";
import { confirmAction } from "./ConfirmDialog";
import { toast } from "./Toast";
import { Unavailable } from "./ui";
import { UpstreamCompare } from "./UpstreamCompare";

type Scope = { org: string; namespace: string };
/** A row the drawer opens: its key and writer, with the versions History opens ticked. */
export type OpenRow = (
  r: Pick<RowRef, "key" | "agent" | "user_id" | "session_id">,
  versions?: [string, string],
) => void;

/** The row's open upstream changes: what memory.get served, less what a settle here cleared. */
export function useUpstreamNow(detail: MemoryDetail | null): UpstreamChange[] {
  U.useSettleMemory();
  const id = detail?.memory_id;
  return id ? (detail.upstream_changes ?? []).filter((c) => !U.settledHere(id, c)) : [];
}

/** The read could not check what the row rests on. */
export const upstreamUnknown = (detail: MemoryDetail | null) =>
  (detail?.degraded ?? []).some((n) => n.includes("upstream_unavailable"));

const edgeId = (c: UpstreamChange) => JSON.stringify([c.key, c.relation]);

/** The upstreams replaced at another key, one per edge, each ticked by default to re-point
 *  before a whole-row settle (Still true, an edit), and their checkboxes. */
export function useRepoints(memoryId: string | undefined, changes: UpstreamChange[]) {
  const [off, setOff] = useState<{ memoryId?: string; ids: string[] }>({ ids: [] });
  const unticked = off.memoryId === memoryId ? off.ids : [];
  const replaced = changes.filter(
    (c): c is UpstreamChange & { successor: RowRef } => !!c.keep_call && U.replacedElsewhere(c),
  );
  const ticked = replaced.filter((c) => !unticked.includes(edgeId(c)));
  const boxes =
    replaced.length === 0 ? null : (
      <div className="space-y-1">
        {replaced.map((c) => {
          const on = !unticked.includes(edgeId(c));
          return (
            <div key={edgeId(c)} className="[overflow-wrap:anywhere]">
              <Checkbox
                label={U.repointBox(c.successor.key, c.key, c.also_settles_other_writers)}
                checked={on}
                onCheckedChange={(v) =>
                  setOff({
                    memoryId,
                    ids: v === true ? unticked.filter((i) => i !== edgeId(c)) : [...unticked, edgeId(c)],
                  })
                }
              />
              {!on && <p className="m-0 text-xs text-text-muted">{U.stopsWatching(c.key)}</p>}
            </div>
          );
        })}
      </div>
    );
  return { ticked, boxes };
}

/** Re-point each ticked edge of the row at `fromKey` before a whole-row settle. The keys it
 *  rests on now, or null when one was refused (toasted): the settle then writes nothing. */
export async function repointFirst(scope: Scope, fromKey: string, ticked: UpstreamChange[]): Promise<string[] | null> {
  if (ticked.length === 0) return [];
  const outcomes = await U.runSettles(
    ticked.map((c) => U.callFor("repoint", c, fromKey, scope.namespace)),
    (call) => linkEdge(scope.org, call),
    () => {},
  );
  for (const o of outcomes)
    if ("error" in o) {
      toast(U.refusalLine(o.error, o.call.to_key), "error");
      return null;
    }
  return outcomes.flatMap((o) => ("result" in o && o.result.repointed_to ? [o.result.repointed_to] : []));
}

/**
 * The memory drawer's Upstream changes section: one line per changed upstream the row rests
 * on, with Open upstream and Compare, then per edge (under its newest line) the settles of
 * that edge alone; then the re-point checkboxes and Still true, which settles them all.
 */
export function UpstreamChangesSection({
  scope,
  memoryKey,
  row,
  changes,
  unknown,
  linkReason,
  repointBoxes,
  stillTrue,
  onOpen,
  onSettled,
}: {
  scope: Scope;
  memoryKey: string;
  row: { memory_id: string; agent: string; user_id: string; session_id: string };
  changes: UpstreamChange[];
  unknown: boolean;
  linkReason: string | null;
  repointBoxes: ReactNode;
  stillTrue: ReactNode;
  onOpen: OpenRow;
  onSettled: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [comparing, setComparing] = useState<string | null>(null);
  if (!unknown && changes.length === 0) return null;

  const settle = async (kind: U.SettleKind, c: UpstreamChange) => {
    if (busy || linkReason) return;
    const others = c.also_settles_other_writers;
    if (kind === "remove" || others > 0) {
      const ok = await confirmAction({ ...U.confirmOf(kind, c, 1, others), danger: kind === "remove" });
      if (!ok) return;
    }
    setBusy(true);
    const where = { namespace: scope.namespace, fromKey: memoryKey };
    try {
      const r = await linkEdge(scope.org, U.callFor(kind, c, memoryKey, scope.namespace));
      // A server a release behind names no settled rows: this row's note is the one settled.
      U.rememberSettled(
        r.notes_settled ?? [
          { upstream_key: c.key, relation: c.relation, change: c.change, changed_at: c.changed_at, rows: [row] },
        ],
        where,
      );
      const also = r.kept_old_edge?.reason === "other_successors" ? r.kept_old_edge.other_successors : [];
      const to = also[0];
      toast(U.behindLine(r, c.key) ?? U.repointLine(r, c.key) ?? U.resultLine(kind, 1, 0), "ok", {
        ...(to
          ? {
              action: {
                label: U.restOnToo(to),
                run: () =>
                  void linkEdge(scope.org, {
                    namespace: scope.namespace,
                    from_key: memoryKey,
                    to_key: to,
                    relation: c.relation,
                  })
                    .then(() => toast(U.nowRestsOn([to]), "ok"))
                    .catch((e: unknown) => toast(U.refusalLine(e, to), "error")),
              },
            }
          : {}),
      });
    } catch (e) {
      toast(U.refusalLine(e, c.key), "error");
    } finally {
      setBusy(false);
      onSettled();
    }
  };

  const act = (label: string, name: string, kind: U.SettleKind, c: UpstreamChange, tip?: string) => (
    <Unavailable reason={linkReason} tip={tip}>
      <Button type="secondary" htmlType="button" disabled={busy} aria-label={name} onClick={() => void settle(kind, c)}>
        {label}
      </Button>
    </Unavailable>
  );

  return (
    <section aria-labelledby="upstream-changes" className="space-y-3 rounded-xl border border-border px-4 py-3">
      <Title type="h3" size="sm" id="upstream-changes">
        {U.SECTION}
      </Title>
      {unknown ? (
        <p className="m-0 text-sm text-text-muted">{U.UNKNOWN}</p>
      ) : (
        <>
          <ul className="m-0 list-none space-y-3 p-0">
            {changes.map((c) => {
              const id = JSON.stringify([c.key, c.relation, c.changed_at, c.memory_id]);
              return (
                <li key={id} className="space-y-2">
                  <p className="m-0 text-sm break-all">
                    {c.key}
                    {U.changePhrase(c)}
                    {c.successor && c.change !== "revised" && (
                      <>
                        {U.REPLACED_BY}
                        <Link
                          component="button"
                          type="button"
                          size="sm"
                          onClick={() => c.successor && onOpen(c.successor)}
                        >
                          {c.successor.key}
                        </Link>
                      </>
                    )}
                  </p>
                  {c.change === "expired" && <p className="m-0 text-sm">{U.expiredLine(c)}</p>}
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="secondary"
                      htmlType="button"
                      aria-label={U.lineNames.openUpstream(c.key)}
                      onClick={() =>
                        onOpen(
                          c,
                          c.change === "revised" && c.version_then && c.version_now
                            ? [c.version_then, c.version_now]
                            : undefined,
                        )
                      }
                    >
                      {U.OPEN_UPSTREAM}
                    </Button>
                    {c.change !== "expired" && (
                      <Button
                        type="secondary"
                        htmlType="button"
                        aria-expanded={comparing === id}
                        aria-label={U.lineNames.compare(c.key)}
                        onClick={() => setComparing((v) => (v === id ? null : id))}
                      >
                        {U.COMPARE}
                      </Button>
                    )}
                    {/* An edge's settles show once, under its newest change, which carries the call. */}
                    {c.keep_call &&
                      (U.replacedElsewhere(c) ? (
                        <>
                          {act(
                            U.restOnInstead(c.successor.key),
                            U.lineNames.restOnInstead(c.successor.key, c.key),
                            "repoint",
                            c,
                            c.successor.key,
                          )}
                          {act(U.keepResting(c.key), U.lineNames.keepResting(c.key), "keep", c, c.key)}
                        </>
                      ) : (
                        act(U.STILL_HOLDS, U.lineNames.stillHolds(c.key), "still", c)
                      ))}
                    {c.keep_call &&
                      (c.change === "retired" || c.change === "expired") &&
                      act(U.noLongerRestsOn(c.key), U.lineNames.noLongerRestsOn(c.key), "remove", c, c.key)}
                  </div>
                  {comparing === id && (
                    <UpstreamCompare
                      change={c}
                      org={scope.org}
                      namespace={scope.namespace}
                      onOpenSuccessor={() => c.successor && onOpen(c.successor)}
                    />
                  )}
                </li>
              );
            })}
          </ul>
          {repointBoxes}
          <div className="flex flex-wrap items-center gap-2">{stillTrue}</div>
        </>
      )}
    </section>
  );
}

/** "Superseded by <key>", the key a link to the row that replaced this one, at this key or
 *  another; `fallback` until that row is read, or when it cannot be. */
export function SupersededBy({
  org,
  memoryId,
  fallback,
  onOpen,
}: {
  org: string;
  memoryId: string;
  fallback: string;
  onOpen: OpenRow;
}) {
  const [row, setRow] = useState<RowRef | null>(null);
  useEffect(() => {
    let live = true;
    setRow(null);
    getMemoryById(org, memoryId, { omit_high_value: true })
      .then((r) => {
        if (live && r.found)
          setRow({
            key: r.memory_key,
            memory_id: memoryId,
            agent: r.agent ?? "",
            user_id: r.user_id ?? "-",
            session_id: r.session_id ?? "-",
          });
      })
      .catch(() => {
        /* the status keeps its words without the link */
      });
    return () => {
      live = false;
    };
  }, [org, memoryId]);
  if (!row) return <>{fallback}</>;
  return (
    <span className="[overflow-wrap:anywhere]">
      {U.SUPERSEDED_BY}
      <Link component="button" type="button" size="sm" onClick={() => onOpen(row)}>
        {row.key}
      </Link>
    </span>
  );
}
