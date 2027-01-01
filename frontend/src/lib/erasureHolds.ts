import type { ErasureHoldFields, WaitingOnHold } from "../api/admin";

/** "H-7", "H-7 and H-9", "H-7, H-9 and H-12". */
export function holdList(names: readonly string[]): string {
  if (names.length <= 1) return names[0] ?? "";
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** Each hold of the waits once, named with its namespace when they span several. */
function holdNames(waiting: readonly WaitingOnHold[]): string[] {
  const spread = new Set(waiting.map((w) => w.namespace)).size > 1;
  const names = waiting.flatMap((w) =>
    w.hold_id === null ? [] : [spread ? `${w.hold_id} in ${w.namespace}` : w.hold_id],
  );
  return [...new Set(names)];
}

const documents = (n: number) => `${n} document${n === 1 ? "" : "s"}`;
const count = (waiting: readonly WaitingOnHold[]) => waiting.reduce((sum, w) => sum + w.documents, 0);

/** The sentence for documents whose hold was released and that the release leg has not
 *  erased yet. */
function releasedTip(n: number): string {
  return n === 1
    ? "1 document whose legal hold was released is erased on the release leg's next pass."
    : `${documents(n)} whose legal holds were released are erased on the release leg's next pass.`;
}

/** Whether a receipt's waits name their holds without a count: its counts are withheld
 *  (`counts_withheld`) and it tells no held documents (`held_skipped` null). A receipt
 *  that tells an org admin its scope counts withholds the rest and still tells these. */
export function holdCountsWithheld(receipt: ErasureHoldFields & { counts_withheld?: boolean }): boolean {
  return receipt.counts_withheld === true && receipt.held_skipped == null;
}

/** The badge an erasure whose documents wait on legal holds carries, with its tooltip;
 *  null when nothing waits. `withheld`: the receipt withholds its hold counts
 *  (`holdCountsWithheld`), so its waits name their holds alone. */
export function holdBadge(
  waiting: readonly WaitingOnHold[] | undefined,
  withheld = false,
): { text: string; tip: string } | null {
  if (!waiting?.length) return null;
  if (withheld) return uncountedBadge(waiting);
  const held = waiting.filter((w) => w.hold_id !== null);
  const released = count(waiting) - count(held);
  const n = count(held);
  if (!n) return { text: `${released} finishing`, tip: releasedTip(released) };
  const names = holdNames(held);
  const several = names.length > 1;
  const on = `on legal hold${several ? "s" : ""} ${holdList(names)}`;
  const tip =
    n === 1
      ? `1 document ${on} is not erased yet. It is erased when the hold is released.`
      : `${documents(n)} ${on} are not erased yet. They are erased when the ${several ? "holds are" : "hold is"} released.`;
  return { text: `${n} on legal hold`, tip: released ? `${tip} ${releasedTip(released)}` : tip };
}

/** Why an erasure answers no count of what legal holds keep (`hold_counts_withheld`). */
export const HELD_WITHHELD = "Any documents legal holds keep aren't counted: labels may hide some documents from you.";

const RELEASED_UNCOUNTED = "Documents whose legal holds were released are erased on the release leg's next pass.";

/** `holdBadge` of a receipt whose counts are withheld: its holds, without a count. */
function uncountedBadge(waiting: readonly WaitingOnHold[]): { text: string; tip: string } {
  const held = waiting.filter((w) => w.hold_id !== null);
  const released = held.length < waiting.length;
  if (!held.length) return { text: "Finishing", tip: RELEASED_UNCOUNTED };
  const names = holdNames(held);
  const several = names.length > 1;
  const tip = `Documents on legal hold${several ? "s" : ""} ${holdList(names)} are not erased yet. They are erased when the ${several ? "holds are" : "hold is"} released.`;
  return { text: "On legal hold", tip: released ? `${tip} ${RELEASED_UNCOUNTED}` : tip };
}

/** The label of an erasure's "Left behind" row: only the namespaces whose holds the caller
 *  reads are counted when the scope reaches others. */
export function leftBehindLabel(partial: boolean | undefined): string {
  return partial ? "Left behind, in namespaces you can read" : "Left behind";
}

/** "1 document waits on", per hold, before its link; for documents whose hold was
 *  released, the whole phrase. `withheld`: the receipt withholds its hold counts
 *  (`holdCountsWithheld`), so the phrase names no count. */
export function waitsOn(w: WaitingOnHold, withheld = false): string {
  if (withheld) return w.hold_id === null ? "documents are erased on the release leg's next pass" : "documents wait on";
  if (w.hold_id === null)
    return `${documents(w.documents)} ${w.documents === 1 ? "is" : "are"} erased on the release leg's next pass`;
  return `${documents(w.documents)} wait${w.documents === 1 ? "s" : ""} on`;
}
