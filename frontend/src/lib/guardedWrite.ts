/**
 * Library writes are guarded by the revision the person opened. An Add creates only
 * (`CREATE_ONLY`); a Replace, an Edit details or a Delete stores only over the revision its
 * view loaded (`overRevision`). A write that finds another document live stores nothing and
 * answers `outcome: "conflict"` with `current`: `conflictOf` reads it, and
 * `WriteConflictNotice` shows it with what the person can do next.
 */
import { useEffect, useState } from "react";
import { type DocumentWriteAnswer, type Identity, type RevisionGuard, liveRevision } from "../api";
import { displaySubject } from "./grantSubject";

type Place = Pick<Identity, "org" | "namespace">;

/** An Add's guard: stored only while no document is live at its address. */
export const CREATE_ONLY: RevisionGuard = { expected_revision: 0 };

/** The guard of a write over the document opened at `revision`. A document no write
 *  numbered opens at 0, which no guard names: it is written unguarded, which numbers it. */
export function overRevision(revision: number): RevisionGuard {
  return revision > 0 ? { expected_revision: revision } : {};
}

/** A write that stored nothing because the document is not the one the person opened. */
export interface WriteConflict {
  sourceUri: string;
  /** The document live now; null when none is. Its writer is "" and its write time null
   *  when not known. */
  current: { revision: number; actor: string; written_at: string | null } | null;
  /** The server's sentence on it, shown as served; "" when it sent none. */
  note: string;
}

/** The conflict a write answered, or null when it stood. An answer without `outcome` comes
 *  from a server a release behind, which ignores the guard: the write was stored. */
export function conflictOf(sourceUri: string, answer: DocumentWriteAnswer): WriteConflict | null {
  const { outcome, current } = answer;
  if (outcome !== "conflict" || !current) return null;
  // A live revision always has its write time.
  return { sourceUri, current: current.written_at ? current : null, note: answer.note ?? "" };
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
  const revision = await liveRevision(place, sourceUri, signal);
  if (revision === (expected === 0 ? null : expected)) return null;
  return { sourceUri, current: revision === null ? null : { revision, actor: "", written_at: null }, note };
}

/** Who wrote a revision, as the server's notes name a writer: "dana (person)",
 *  "ci-bot (agent)", "Loom (knowledge-source-sync)"; "" when none is recorded. */
export function writerLabel(actor: string): string {
  if (!actor) return "";
  if (actor.startsWith("worker:")) return `Loom (${actor.slice("worker:".length)})`;
  const name = displaySubject(actor.replace(/^(human|process):/, ""));
  return actor.startsWith("human:") ? `${name} (person)` : `${name} (agent)`;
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
   *  when no document is live. */
  revision: number | null;
  /** Set when no document is live: there is nothing to write over. */
  conflict: WriteConflict | null;
  /** Why the read failed; null otherwise. */
  error: unknown;
}

const READING: OpenedRevision = { revision: null, conflict: null, error: null };

/** The revision a dialog's write over `sourceUri` is guarded by: `known` when its opener
 *  loaded the document, else read as the dialog opens. A null address reads nothing. */
export function useOpenedRevision(place: Place, sourceUri: string | null, known?: number): OpenedRevision {
  const { org, namespace } = place;
  const key = `${org}/${namespace}/${sourceUri}`;
  const [read, setRead] = useState<{ key: string; opened: OpenedRevision } | null>(null);
  useEffect(() => {
    if (sourceUri === null || known !== undefined) return;
    const stop = new AbortController();
    const settle = (opened: OpenedRevision) => !stop.signal.aborted && setRead({ key, opened });
    liveRevision({ org, namespace }, sourceUri, stop.signal).then(
      (revision) =>
        settle(
          revision === null
            ? { ...READING, conflict: { sourceUri, current: null, note: "" } }
            : { ...READING, revision },
        ),
      (error: unknown) => settle({ ...READING, error }),
    );
    return () => {
      stop.abort();
      // A dialog opened again reads the revision again rather than show the one it read.
      setRead(null);
    };
  }, [key, org, namespace, sourceUri, known]);
  if (known !== undefined) return { ...READING, revision: known };
  // A read of another document, or of another place, is not this one's.
  return read?.key === key ? read.opened : READING;
}
