// The clean-up report and what a person does with its rows, behind Memories → Clean up.
import { applyMemories, type Identity, type MemoryApplyWrite, post, type RequestOpts } from "../api";
import { CHANGED } from "../lib/bulkChangeWords";
import { UNREAD } from "../lib/cleanUpWords";

export type CleanUpGroup = "misleading" | "unused" | "not_served";
export type CleanUpAction = "expire" | "demote";

/** One memory a group lists, and why. */
export interface CleanUpRow {
  memory_key: string;
  memory_id: string;
  /** The version the row is changed at, as text: the number is past 2^53. */
  version_text: string;
  agent: string;
  user_id: string;
  session_id: string;
  reason: string;
  /** The last UTC day it was served; "" when it never was. */
  last_served_on: string;
  /** What it was written from; "" when it names nothing. */
  source_ref: string;
}

/** One page of a group. */
export interface CleanUpPage {
  rows: CleanUpRow[];
  /** The group's memories, those past the rows the report lists included. */
  total: number;
  next: string | null;
  /** Whether a memory expired here can be restored; `whyNot` when it cannot. */
  mayExpire: boolean;
  whyNot: string;
  /** Null when 90 days of reads are kept; else the group is not judged, and this is the UTC
   *  day reads are kept since, "" for none. */
  since: string | null;
}

interface CleanUpAnswer {
  groups: Array<{ group: CleanUpGroup; total: number }>;
  rows: CleanUpRow[];
  next_cursor?: string | null;
  may_expire: boolean;
  why_not: string;
  receipts_since?: string | null;
  degraded?: string[];
}

type Place = Pick<Identity, "org" | "namespace">;

/** A page of `group`, the first without a `cursor`. Rejects when the server could not read
 *  the group. */
export async function readCleanUp(
  { org, namespace }: Place,
  group: CleanUpGroup,
  { limit, cursor, signal }: { limit: number; cursor?: string } & RequestOpts,
): Promise<CleanUpPage> {
  const answer = await post<CleanUpAnswer>("/v1/memory.clean_up", { org, namespace, group, limit, cursor }, signal);
  if (answer.degraded?.includes(`memory.clean_up: ${group}_unread`)) throw new Error(UNREAD);
  return {
    rows: answer.rows,
    total: answer.groups.find((g) => g.group === group)?.total ?? 0,
    next: answer.next_cursor ?? null,
    mayExpire: answer.may_expire,
    whyNot: answer.why_not,
    since: answer.receipts_since ?? null,
  };
}

/** What a change did to the rows it named. */
export interface CleanUpResult {
  applied: CleanUpRow[];
  /** The rows left because they were written again, or went, since they were listed. */
  changed: number;
  /** The rows already as the action would leave them. */
  same: number;
  /** Why each other row was left, in the server's words. */
  refused: string[];
  /** What stopped the calls, or null: `applied` holds what the ones before it changed. */
  error: unknown;
}

const ROWS_A_CALL = 500;
const CHANGE: Record<CleanUpAction, Pick<MemoryApplyWrite, "action" | "expire" | "demote">> = {
  // One second is the least an expiry takes; a tombstone can be restored for 14 days.
  expire: { action: "expire", expire: { ttl_seconds: 1, on_expire: "tombstone" } },
  demote: { action: "demote", demote: { confidence_factor: 0.5 } },
};

/** Expire `rows` or lower their confidence, each at the version listed, with one call for
 *  each writer among them. */
export async function applyCleanUp(
  place: Place,
  rows: readonly CleanUpRow[],
  action: CleanUpAction,
  reason: string,
): Promise<CleanUpResult> {
  const writers = new Map<string, CleanUpRow[]>();
  for (const row of rows) {
    const writer = JSON.stringify([row.agent, row.user_id, row.session_id]);
    const theirs = writers.get(writer);
    if (theirs) theirs.push(row);
    else writers.set(writer, [row]);
  }
  const result: CleanUpResult = { applied: [], changed: 0, same: 0, refused: [], error: null };
  try {
    for (const theirs of writers.values())
      for (let at = 0; at < theirs.length; at += ROWS_A_CALL) {
        const part = new Map(theirs.slice(at, at + ROWS_A_CALL).map((row) => [row.memory_key, row]));
        const { agent, user_id, session_id } = theirs[at];
        const answer = await applyMemories(place, {
          agent,
          user_id,
          session_id,
          target: { rows: [...part.values()].map((r) => ({ memory_key: r.memory_key, version: r.version_text })) },
          ...CHANGE[action],
          reason,
          dry_run: false,
        });
        for (const { memory_key, status, detail } of answer.rows) {
          const row = part.get(memory_key);
          if (status === "applied" && row) result.applied.push(row);
          else if (status === "noop") result.same += 1;
          else if (CHANGED.test(detail)) result.changed += 1;
          else result.refused.push(detail || status);
        }
      }
  } catch (e) {
    result.error = e;
  }
  return result;
}
