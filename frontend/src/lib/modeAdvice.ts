// Applying a catalogue card's mode advice: the one update an admin's Apply sends for a move,
// and the words of its confirm step. Pure: no request, no view. A move reads in words
// through `catalogCard.moveLine`.
import type { ModeMove, RungView } from "../api/catalog";
import { ROLLING_KINDS } from "./knowledgeSources";
import { rungWords } from "./sourceContract";

/** The one change Apply sends, and the field of it an older server may name as ignored. */
export type MoveApply =
  | { field: "modes"; changes: { modes: Record<string, RungView> } }
  | { field: "kind_options"; changes: { kind_options: { rolling_days: number } } };

/** The words a not-applied line shows for each field Apply sends. */
export const APPLY_LABELS: Readonly<Record<MoveApply["field"], string>> = {
  modes: "the mode",
  kind_options: "the rolling window",
};

/** The update Apply sends for `move` on a source of `kind`, or null when the reader may not
 *  set the mode. The move's `to` goes as the server served it, never rebuilt from words. A
 *  rolling source's mode is its window, so a move to a rolling rung on a rolling kind sets
 *  the window's days; any other move sets the data set's rung, which a source of a rolling
 *  kind takes when it keeps no window (the only one advised a rung other than rolling). */
export function moveApply(kind: string, move: ModeMove): MoveApply | null {
  if (!move.applicable) return null;
  if (ROLLING_KINDS.includes(kind) && move.to.name === "rolling" && move.to.days !== null)
    return { field: "kind_options", changes: { kind_options: { rolling_days: move.to.days } } };
  return { field: "modes", changes: { modes: { [move.data_set]: move.to } } };
}

/** The confirm step's question: "Change issues from live to rolling (28 days)? This is
 *  audited." */
export function applyQuestion(move: ModeMove): string {
  return `Change ${move.data_set} from ${rungWords(move.current)} to ${rungWords(move.to)}? This is audited.`;
}

/** What a taken Apply says: "Changed issues of team-wiki to rolling (28 days)." */
export function appliedLine(name: string, move: ModeMove): string {
  return `Changed ${move.data_set} of ${name} to ${rungWords(move.to)}.`;
}
