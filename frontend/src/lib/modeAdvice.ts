// Applying a catalogue card's mode advice: the one update an admin's Apply sends for a move,
// and the words of its confirm step. Pure: no request, no view. A move reads in words
// through `catalogCard.moveLine`.
import type { CatalogCard, ModeMove, RungView } from "../api/catalog";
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

/** Whether a card's source has its rolling window for its mode, as `isRolling` reads a
 *  listed source: one of a rolling kind that Loom syncs, not a worker's. */
export function cardRolling(card: Pick<CatalogCard, "kind" | "engine">): boolean {
  return ROLLING_KINDS.includes(card.kind) && card.engine === "native";
}

/** The update Apply sends for `move`, or null when the reader may not set the mode. The
 *  move's `to` goes as the server served it, never rebuilt from words. A source whose mode
 *  is its rolling window (`rolling`, as `isRolling` reads it: a Drive source Loom syncs)
 *  refuses a rung for a data set, so a move to a rolling rung sets the window's days, as
 *  the wire's `ModeMove.to` says; the advice moves such a source to no other rung. No rule
 *  of the advice changes a window, so the server sends such a source no move: this branch
 *  is the wire's contract, not a path the advice takes. Any other source takes the data
 *  set's rung, a Drive source a worker syncs included, which keeps no window and takes no
 *  kind options. */
export function moveApply(rolling: boolean, move: ModeMove): MoveApply | null {
  if (!move.applicable) return null;
  if (rolling && move.to.name === "rolling" && move.to.days !== null)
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
