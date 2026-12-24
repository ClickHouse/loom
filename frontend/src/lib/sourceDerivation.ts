import { fmtInt } from "./format";

/** A source's re-derivation after a change of its link profile, as knowledge.source.list
 *  and knowledge.source.inspect answer it: its state and profile version to every reader,
 *  and its counts only where the server shows the source's sync counts (0 and {}
 *  elsewhere). Absent from an older server, and null where it could not be read. */
export interface SourceDerivation {
  profile_version: number;
  /** "current", "backfill", "catch_up" or "cancelled"; a later server may send another,
   *  which reads as no backfill. */
  state: string;
  done?: number;
  total?: number;
  /** The items the backfill gave up on, by reason. */
  unprocessed?: Record<string, number>;
  started_at?: string;
  finished_at?: string;
}

type Shown = SourceDerivation | null | undefined;

/** Under Jobs' Cancel: what a cancel stops, and what goes on. */
export const DERIVATION_CANCEL_HELP = "Stops the backfill. Items the sync reads again still re-derive.";

const CANCEL_STOPS = "the backfill stops; items the sync reads again still re-derive";

/** Whether a backfill or catch-up walks the source's items now. */
export function derivationRunning(d: Shown): boolean {
  return d?.state === "backfill" || d?.state === "catch_up";
}

export function derivationCancelled(d: Shown): boolean {
  return d?.state === "cancelled";
}

/** "1,200 / 5,000" when the answer holds the total, else "". */
function examined(d: SourceDerivation): string {
  const total = d.total ?? 0;
  return total > 0 ? `${fmtInt(d.done ?? 0)} / ${fmtInt(total)}` : "";
}

/** The list's progress text while a backfill runs and the answer holds its counts:
 *  "Re-deriving 1,200 / 5,000"; "" otherwise. */
export function derivationProgress(d: Shown): string {
  const counts = d && derivationRunning(d) ? examined(d) : "";
  return counts ? `Re-deriving ${counts}` : "";
}

/** A cancelled backfill in words, with where it stopped when the answer holds it. */
export function cancelledLine(d: SourceDerivation): string {
  const counts = examined(d);
  return `Cancelled${counts ? ` at ${counts}` : ""}: ${CANCEL_STOPS}`;
}

/** The backfill in words: running, with how far it has come, or cancelled; "" while it is
 *  current or in a state this dashboard does not know. */
export function derivationLine(d: Shown): string {
  if (!d) return "";
  if (derivationCancelled(d)) return cancelledLine(d);
  if (!derivationRunning(d)) return "";
  const lead = `${d.state === "backfill" ? "Backfill" : "Catch-up"} to profile version ${fmtInt(d.profile_version)}`;
  const counts = examined(d);
  return counts ? `${lead}: ${counts} items examined` : `${lead} under way`;
}

/** The reasons the backfill gave up on items, with how many, by reason; [] for none. */
export function unprocessedReasons(d: Shown): [string, number][] {
  return Object.entries(d?.unprocessed ?? {})
    .filter(([, n]) => typeof n === "number" && n > 0)
    .sort(([a], [b]) => a.localeCompare(b));
}
