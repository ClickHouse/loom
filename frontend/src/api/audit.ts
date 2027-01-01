// The memories Loom retired on its own. The audit-log read, which only pages call, is in
// auditLog.ts, so it loads with them.
import { memoryHistory, post } from "../api";
import type { Identity, RequestOpts } from "../api";
import { inTurn } from "../lib/inTurn";

/** Why Loom retired a memory (`server/memory/app/auto_resolution.py`): on its own, because
 *  a person kept a session memory in review that replaces it (`kept_in_review`), because
 *  a decision.record named it in `supersedes` (`decision_supersedes`), or because the
 *  namespace's automatic clean-up expired it (`clean_up_misleading`, `clean_up_unused`). */
export type AutoResolveReason =
  | "conflict_resolver"
  | "same_key_newest_wins"
  | "newest_wins_contradiction"
  | "value_update"
  | "kept_in_review"
  | "decision_supersedes"
  | "clean_up_misleading"
  | "clean_up_unused";

/** The reasons of the automatic clean-up: it expires a memory, and nothing replaces it. */
export const CLEAN_UP_REASONS: readonly string[] = [
  "clean_up_misleading",
  "clean_up_unused",
] satisfies AutoResolveReason[];

/** A memory's state now (`memory.statuses`). */
export interface MemoryState {
  status: string;
  /** The memory it is retired behind; "" when the reader may not read that memory. */
  superseded_by: string;
  /** Its expiry has passed and its deletion is not written yet: no read serves it. */
  expired?: boolean;
  /** On an expired or deleted memory of the automatic clean-up: that expiry, or a delete right
   *  after it, is still the last thing that happened to the memory. Absent when not known. */
  as_cleaned_up?: boolean;
}

/** One retired row of a `memory.auto_supersede` audit row: ids, keys and identity, no value. */
export interface AutoResolvedRow {
  memory_id: string;
  memory_key: string;
  agent: string;
  user_id: string;
  session_id: string;
  superseded_by: string;
  superseded_by_key?: string;
  /** The conflict resolver's verdict on the pair (`update`). */
  label?: string;
  /** The re-read after the write could not confirm the retirement took effect. */
  unconfirmed?: boolean;
  /** What the automatic clean-up found: its group's words and counts. */
  detail?: string;
  reason: AutoResolveReason | string;
  /** When the retirement was recorded (the audit row's `ts`). */
  ts: string;
  /** The retired row's state now (`memory.statuses`); absent when that read failed or did
   *  not return the id. */
  current?: MemoryState;
  /** The state of the memory in the Replaced by column, when the row names its key. */
  replacement?: MemoryState;
}

/** memory_id -> its state now, for ids in the namespace. */
export async function memoryStatuses(
  id: Pick<Identity, "org" | "namespace">,
  memoryIds: string[],
  opts: RequestOpts = {},
): Promise<Map<string, MemoryState>> {
  const out = new Map<string, MemoryState>();
  if (memoryIds.length === 0) return out;
  const res: { rows?: (Partial<MemoryState> & { memory_id: string; status: string })[] } = await post(
    "/v1/memory.statuses",
    { org: id.org, namespace: id.namespace, memory_ids: memoryIds },
    opts.signal,
  );
  for (const r of res.rows || [])
    out.set(r.memory_id, { status: r.status, superseded_by: r.superseded_by ?? "", expired: r.expired });
  return out;
}

/** The tag of the version that expires a memory in the automatic clean-up, which takes none
 *  twice. Every later version keeps it. */
const CLEAN_UP_TAKEN = "clean-up:taken";

/** `MemoryState.as_cleaned_up`: whether the newest version, a delete aside, is the first one
 *  with the tag. The state alone does not tell: a memory that an Undo brought back can expire
 *  or be deleted again. The delete is the sweep's or anyone's: their versions read the same. */
async function asCleanedUp(
  id: Pick<Identity, "org" | "namespace">,
  { memory_id, agent, user_id, session_id, memory_key }: AutoResolvedRow,
  opts: RequestOpts,
): Promise<boolean | undefined> {
  const { rows } = await memoryHistory({ ...id, agent, user_id, session_id }, memory_key, 3, {}, opts);
  if (rows.length === 0) return undefined;
  // A save of a deleted key makes another memory, which the clean-up can take too.
  if (rows[0].memory_id !== memory_id) return false;
  const [last, before] = rows.slice(rows[0].tombstoned_at ? 1 : 0).map((v) => !!v.tags?.includes(CLEAN_UP_TAKEN));
  return !!last && !before;
}

/** How many histories `autoResolvedNow` reads at once. */
const HISTORIES_AT_ONCE = 4;

/** `rows`, each with its state now. */
export async function autoResolvedNow(
  id: Pick<Identity, "org" | "namespace">,
  rows: AutoResolvedRow[],
  opts: RequestOpts = {},
): Promise<AutoResolvedRow[]> {
  const ids = new Set(rows.map((r) => r.memory_id));
  for (const r of rows) if (r.superseded_by && r.superseded_by_key) ids.add(r.superseded_by);
  const now = await memoryStatuses(id, [...ids], opts);
  return inTurn(rows, HISTORIES_AT_ONCE, async (r) => {
    const current = now.get(r.memory_id);
    const gone = current?.expired || current?.status === "deleted";
    if (!gone || !CLEAN_UP_REASONS.includes(r.reason)) return { ...r, current, replacement: now.get(r.superseded_by) };
    const as_cleaned_up = await asCleanedUp(id, r, opts).catch(() => undefined);
    return { ...r, current: { ...current, as_cleaned_up } };
  });
}

/** How far back the Auto-resolved tab looks by default. */
export const AUTO_RESOLVED_WINDOW_MS = 30 * 24 * 60 * 60 * 1000;

/** The start of the Auto-resolved tab's window as of now: 30 days back. */
export function autoResolvedSince(): string {
  return new Date(Date.now() - AUTO_RESOLVED_WINDOW_MS).toISOString();
}

/** One page of the memories Loom retired on its own in a namespace, newest record first
 *  (`memory.auto_retirements`, which keeps only the entries inside the caller's read
 *  scope). A page is about `limit` retired memories (default 50): a record is never split
 *  across pages. `since` defaults to 30 days back (`autoResolvedSince`); for the next,
 *  older page pass the returned `next_cursor` as `cursor` with the `since` the first page
 *  was read with, since the cursor is bound to it. `current`: each row's state now,
 *  unless `withCurrent` is false. */
export async function listAutoResolved(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit?: number; since?: string; cursor?: string; withCurrent?: boolean } & RequestOpts = {},
): Promise<{ rows: AutoResolvedRow[]; next_cursor: string | null }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit ?? 50,
    since: opts.since ?? autoResolvedSince(),
  };
  if (opts.cursor) body["cursor"] = opts.cursor;
  const page: { rows?: AutoResolvedRow[]; next_cursor?: string | null } = await post(
    "/v1/memory.auto_retirements",
    body,
    opts.signal,
  );
  let out: AutoResolvedRow[] = (page.rows || []).map((r) => ({
    ...r,
    // Absent when empty: the tab shows them only when set.
    superseded_by_key: r.superseded_by_key || undefined,
    label: r.label || undefined,
    unconfirmed: r.unconfirmed || undefined,
    detail: r.detail || undefined,
  }));
  if (opts.withCurrent !== false && out.length > 0) {
    try {
      out = await autoResolvedNow(id, out, { signal: opts.signal });
    } catch (e) {
      if (opts.signal?.aborted) throw e;
      // Unknown: the tab offers Undo, and a repeat Undo of a restored row answers restored.
    }
  }
  return { rows: out, next_cursor: page.next_cursor ?? null };
}
