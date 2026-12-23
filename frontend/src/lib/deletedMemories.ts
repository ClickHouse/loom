// The words of a memory's delete and of its row in Memories → Recently deleted. A delete
// someone asked for (Delete in the drawer or on a profile section, Delete… on ticked rows,
// Forget memories, an agent's memory.delete) refuses the removed text from then on, so no
// restore brings it back. A row an expiry or a retirement removed comes back for 14 days.
// Pure: no request, no state.
import { ApiError } from "./errors";

/** What a delete does to the text it removes, said in its confirm: of one memory, or of
 *  several. */
export const deleteRefuses = (n = 1) =>
  n === 1
    ? "Its text is refused in this namespace from then on: it cannot be restored or saved again."
    : "Their text is refused in this namespace from then on: they cannot be restored or saved again.";

/** The same as a sentence of its own, where the memories are not named before it. */
export const DELETED_STAY_REFUSED =
  "Deleted memories cannot be restored or saved again: their text is refused in this namespace from then on.";

/** What to do in place of deleting a memory, or a profile section, that is only wrong. */
export const EDIT_INSTEAD = "To correct a wrong value, edit it instead.";

/** The trace of the tombstone a delete of one version wrote (`DELETE_VERSION_TRACE` in
 *  server/memory/domain/delete_marks.py). */
const DELETE_VERSION_TRACE = "memory.delete_version:";

/** Whether a deleted row's trace says its delete refused the text. False says nothing:
 *  memory.delete and memory.clear refuse the text too and leave no mark on a list entry,
 *  as an expiry leaves none. */
export function deleteRefusedText(sourceTrace: string | undefined): boolean {
  return !!sourceTrace?.startsWith(DELETE_VERSION_TRACE);
}

/** A deleted row's line, after its time: its text is refused. */
export const REFUSED_LINE = "its text is refused, so it cannot be restored";
/** After the days left to restore a row whose trace does not tell. */
export const UNLESS_REFUSED = ", unless a delete refused its text";
/** Recently deleted with no row. */
export const NONE_DELETED =
  "Deleted memories are listed here for 14 days. A restore brings one back unless a delete refused its text.";

/** Whether a restore failed because a delete refused the row's text (422, reason
 *  `forgotten`). */
export function restoreRefused(err: unknown): boolean {
  return err instanceof ApiError && err.detail.reason === "forgotten";
}

/** The notice of a restore a refusal stopped. */
export const restoreRefusedText = (key: string) =>
  `${key} was not restored: a delete refused its text in this namespace.`;
