// A session's code steps and its memory reads as one list in time order. Pure.
import type { TimelineStep } from "../api/agentUse";
import type { MemoryRead } from "../api/session";
import { parseChTime } from "./chTime";

export type Row =
  | { kind: "code"; step: TimelineStep; index: number }
  | { kind: "memory"; read: MemoryRead; id: string };

const time = (ts: string): number => parseChTime(ts)?.getTime() ?? 0;

/** The whole second `ts` lies in. */
export const secondOf = (ts: string): number => Math.floor(time(ts) / 1000);

/** The two lists, each in time order, as one; on a tie the memory step is first. While more
 *  code steps can be loaded, the memory steps after the last loaded one are held back, or
 *  they would jump when the next page lands. */
export function mergeSteps(code: TimelineStep[], reads: MemoryRead[], codeHasMore: boolean): Row[] {
  const rows: Row[] = [];
  let next = 0;
  const readsUntil = (at: number) => {
    for (; next < reads.length && time(reads[next].ts) <= at; next++) {
      const read = reads[next];
      rows.push({ kind: "memory", read, id: `${read.request_id || read.ts}-${next}` });
    }
  };
  code.forEach((step, index) => {
    readsUntil(time(step.ts));
    rows.push({ kind: "code", step, index });
  });
  if (!codeHasMore) readsUntil(Infinity);
  return rows;
}

/** A row's name in the list: a code step's place, which pages only append to, or a read's id. */
export const rowKey = (row: Row): string => (row.kind === "code" ? codeKey(row.index) : `m${row.id}`);
export const codeKey = (index: number): string => `c${index}`;

/** The whole seconds in which both a memory step and a code step happened: a code call and a
 *  memory read record no finer time, so their order within one is not known. */
export function sharedSeconds(code: TimelineStep[], reads: MemoryRead[]): ReadonlySet<number> {
  const seconds = new Set(reads.map((r) => secondOf(r.ts)));
  return new Set(code.map((s) => secondOf(s.ts)).filter((s) => seconds.has(s)));
}
