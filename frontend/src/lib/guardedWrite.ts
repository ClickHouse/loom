/**
 * Library writes are guarded by the revision the person opened. An Add creates only
 * (`CREATE_ONLY`); a Replace, an Edit details or a Delete stores only over the revision its
 * view loaded (`overRevision`), and a row's action only while that revision's text is the
 * one its list row showed (`changedSinceListed`). A write that finds another document live
 * stores nothing and answers `outcome: "conflict"` with `current`: `conflictOf` reads it,
 * and `WriteConflictNotice` shows it with what the person can do next.
 */
import { useEffect, useState } from "react";
import { type DocumentWriteAnswer, type Identity, type LiveRevision, type RevisionGuard, liveRevision } from "../api";
import { parseChTime } from "./chTime";

type Place = Pick<Identity, "org" | "namespace">;

/** An Add's guard: stored only while no document is live at its address. */
export const CREATE_ONLY: RevisionGuard = { expected_revision: 0 };

/** The guard of a write over the document opened at `revision`. A document no write
 *  numbered opens at 0, which no guard names: it is written unguarded, and only a Replace
 *  numbers it. */
export function overRevision(revision: number): RevisionGuard {
  return revision > 0 ? { expected_revision: revision } : {};
}

/** A write that stored nothing because the document is not the one the person opened. */
export interface WriteConflict {
  sourceUri: string;
  /** The document live now and when its text was written; null when none is. Its writer is
   *  "" when not known: a read of the live document names none. */
  current: { revision: number; actor: string; written_at: string } | null;
  /** The server's sentence on it, shown as served; "" when it sent none. */
  note: string;
}

/** `live` as a conflict names it. */
function currentOf({ revision, ingested_at }: LiveRevision): NonNullable<WriteConflict["current"]> {
  return { revision, actor: "", written_at: ingested_at };
}

/** The conflict a write answered, or null when it stood. An answer without `outcome` comes
 *  from a server a release behind, which ignores the guard: the write was stored. */
export function conflictOf(sourceUri: string, answer: DocumentWriteAnswer): WriteConflict | null {
  const { outcome, current } = answer;
  if (outcome !== "conflict" || !current) return null;
  const { revision, actor, written_at } = current;
  // A live revision always has its write time.
  return { sourceUri, current: written_at ? { revision, actor, written_at } : null, note: answer.note ?? "" };
}

/** The conflict the document live at `sourceUri` now makes with `guard`, or null when the
 *  guard holds: for a file, whose job meets its guard only once it publishes. */
export async function liveConflict(
  place: Place,
  sourceUri: string,
  guard: RevisionGuard,
  signal?: AbortSignal,
  note = "",
): Promise<WriteConflict | null> {
  const expected = guard.expected_revision;
  if (expected === undefined) return null;
  const live = await liveRevision(place, sourceUri, signal);
  if ((live?.revision ?? null) === (expected === 0 ? null : expected)) return null;
  return { sourceUri, current: live && currentOf(live), note };
}

/** The conflict of a write over the document a list row showed, whose text was written at
 *  `listedAt` (the row's `ingested_at`), when the text live now was written at another
 *  time: the person's form or choice came from a revision they never saw. Null when the
 *  times match, as after an edit of details, which the guard does not see either. */
export function changedSinceListed(sourceUri: string, listedAt: string, live: LiveRevision): WriteConflict | null {
  // As times: one time may be written with or without its zone.
  if (parseChTime(listedAt)?.getTime() === parseChTime(live.ingested_at)?.getTime()) return null;
  return { sourceUri, current: currentOf(live), note: "" };
}

// The Loom workers that own their documents' source fields, named as the server's notes
// name them.
const SOURCE_OWNERS = new Map([
  ["worker:knowledge-source-sync", "a document source's sync"],
  ["worker:code-repo-documents", "the code index, from a repository's Markdown file"],
]);

/** Who wrote a revision, as the server's notes name a writer: "dana (person)",
 *  "ci-bot (agent)", "a document source's sync", "Loom (structured-profile)"; "" when
 *  none is recorded. */
export function writerLabel(actor: string): string {
  if (!actor) return "";
  const owner = SOURCE_OWNERS.get(actor);
  if (owner) return owner;
  if (actor.startsWith("worker:")) return `Loom (${actor.slice("worker:".length)})`;
  if (actor.startsWith("human:")) return `${actor.slice("human:".length)} (person)`;
  return `${actor.replace(/^process:/, "")} (agent)`;
}

/** `uri` with the first `-2`, `-3`… not in `taken`, before its last segment's extension
 *  (`guides/setup-2.md`), as a repository document's address takes one. */
export function freeAddress(uri: string, taken: ReadonlySet<string>): string {
  const dot = uri.lastIndexOf(".");
  const cut = dot > uri.lastIndexOf("/") + 1 ? dot : uri.length;
  for (let n = 2; ; n++) {
    const next = `${uri.slice(0, cut)}-${n}${uri.slice(cut)}`;
    if (!taken.has(next)) return next;
  }
}

/** What a dialog read of the document it writes over. */
export interface OpenedRevision {
  /** The revision its write is guarded by; null while it is read, when the read failed and
   *  when it found a conflict. */
  revision: number | null;
  /** Set when there is nothing to write over: no document is live, or its text was written
   *  since the list row the dialog was filled from. */
  conflict: WriteConflict | null;
  /** Why the read failed; null otherwise. */
  error: unknown;
}

const READING: OpenedRevision = { revision: null, conflict: null, error: null };

/** What a dialog filled from a list row written at `listedAt` opens over, `live`. */
function opening(sourceUri: string, listedAt: string, live: LiveRevision | null): OpenedRevision {
  if (!live) return { ...READING, conflict: { sourceUri, current: null, note: "" } };
  const conflict = changedSinceListed(sourceUri, listedAt, live);
  return conflict ? { ...READING, conflict } : { ...READING, revision: live.revision };
}

/** The revision a dialog's write over `sourceUri` is guarded by, for a dialog filled from
 *  the list row whose text was written at `listedAt`: `known` when its opener loaded the
 *  document, else read as the dialog opens. A null address reads nothing. */
export function useOpenedRevision(
  place: Place,
  sourceUri: string | null,
  listedAt: string,
  known?: LiveRevision,
): OpenedRevision {
  const { org, namespace } = place;
  const reads = known ? null : sourceUri;
  const key = `${org}/${namespace}/${listedAt}/${sourceUri}`;
  const [read, setRead] = useState<{ key: string; opened: OpenedRevision } | null>(null);
  useEffect(() => {
    if (reads === null) return;
    const stop = new AbortController();
    const settle = (opened: OpenedRevision) => !stop.signal.aborted && setRead({ key, opened });
    liveRevision({ org, namespace }, reads, stop.signal).then(
      (live) => settle(opening(reads, listedAt, live)),
      (error: unknown) => settle({ ...READING, error }),
    );
    return () => {
      stop.abort();
      // A dialog opened again reads the revision again rather than show the one it read.
      setRead(null);
    };
  }, [key, org, namespace, reads, listedAt]);
  if (known && sourceUri !== null) return opening(sourceUri, listedAt, known);
  // A read of another document, or of another place, is not this one's.
  return read?.key === key ? read.opened : READING;
}
