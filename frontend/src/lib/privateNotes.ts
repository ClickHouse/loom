// A person's own private notes about a team. They live in the person's own namespace, and the
// server answers them beside the team's rows, which count none of them.
import type { MemoryListEntry, MemoryListResponse, SearchHit, WhoAmI } from "../api";
import { ACCESS_LOADING } from "./callReason";
import { parseChTime } from "./chTime";

/** The tag of a private note, before the namespace it is about. */
export const PRIVATE_TAG = "private-to:";
/** Beside a bulk action's count of rows. */
export const NOT_INCLUDED = "Private notes are not included.";
const WHO_READS_IT = "With Private on, your team cannot read the note. Your organisation's admins can.";
const NO_SIGN_IN = "Everyone who can reach this server reads everything on it, so a note here cannot be private.";
const UNKNOWN = "This server did not say whether it can keep a note private. Reload the page to ask again.";

/** Whether the caller can keep a note about `namespace` private, and the line under the switch:
 *  who reads the note, or why it cannot be kept (commands in backticks). */
export function privateSwitch(whoami: WhoAmI | null, namespace: string): { available: boolean; line: string } {
  const answer = whoami?.private_notes;
  if (answer?.available) return { available: true, line: WHO_READS_IT };
  if (answer) return { available: false, line: answer.fix.replaceAll("<team>", namespace) };
  if (!whoami) return { available: false, line: ACCESS_LOADING };
  return { available: false, line: whoami.authenticated ? UNKNOWN : NO_SIGN_IN };
}

/** Whether a row of `namespace`'s list is a private note beside its rows, not one of them. On
 *  the person's own namespace their notes are the rows. */
export function isBeside(namespace: string, row: Pick<MemoryListEntry, "private" | "namespace">): boolean {
  return !!row.private && !!row.namespace && row.namespace !== namespace;
}

/** The private notes a list answered, each in the namespace that holds it. */
export function notesOf(r: MemoryListResponse): MemoryListEntry[] {
  return (r.private_entries ?? []).map((e) => ({ ...e, namespace: r.private_namespace }));
}

const timeOf = (e: MemoryListEntry) => parseChTime(e.created_at)?.getTime() ?? 0;

/** The newest-first `rows` with the newest-first `notes` at their dates. */
export function withNotes(rows: MemoryListEntry[], notes: MemoryListEntry[]): MemoryListEntry[] {
  if (notes.length === 0) return rows;
  const out: MemoryListEntry[] = [];
  let n = 0;
  for (const row of rows) {
    while (n < notes.length && timeOf(notes[n]) >= timeOf(row)) out.push(notes[n++]);
    out.push(row);
  }
  return [...out, ...notes.slice(n)];
}

/** The notes of one page of the rows: those `withNotes` puts at or after `first`, the page's
 *  first row, and before `next`, the next page's. Null: the page is the list's first or last. */
export function notesBetween(
  notes: MemoryListEntry[],
  first: MemoryListEntry | null,
  next: MemoryListEntry | null,
): MemoryListEntry[] {
  return notes.filter((n) => (!first || timeOf(n) < timeOf(first)) && (!next || timeOf(n) >= timeOf(next)));
}

/** A search's ranked hits with the private ones, each ahead of the first hit less similar. */
export function withPrivateHits(hits: SearchHit[], own: SearchHit[] = []): SearchHit[] {
  const out = [...hits];
  for (const hit of own) {
    const at = out.findIndex((h) => h.similarity < hit.similarity);
    out.splice(at < 0 ? out.length : at, 0, hit);
  }
  return out;
}
