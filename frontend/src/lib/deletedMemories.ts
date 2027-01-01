// The words of a memory's delete and of its row in Memories → Recently deleted. A delete
// someone asked for (Delete in the drawer or on a profile section, Delete… on ticked rows,
// Forget memories, an agent's memory.delete) refuses the removed text for good: no restore
// brings the row back, and a later memory that contains the text, whatever its case and
// spacing, is not saved for the row's user in the namespace, under any agent or session.
// Another user's memory of that text is saved. An erasure refuses a text the same way. A row
// an expiry, a retirement, a conflict drop, a duplicate resolve or a withdrawal removed comes
// back for 14 days. Pure: no request, no state.
import { ApiError } from "./errors";

const severalRefuse = (them: string) =>
  `Deleting ${them} refuses their text for good: they cannot be restored, and a later memory for the same user in this namespace that contains one of these texts is not saved.`;

/** What a delete does to the text it removes, said in its confirm: of one memory, or of
 *  several. */
export const deleteRefuses = (n = 1) =>
  n === 1
    ? "Deleting it refuses its text for good: it cannot be restored, and a later memory for the same user in this namespace that contains this text is not saved."
    : severalRefuse("them");

/** The same as a sentence of its own, where the memories are not named before it. */
export const DELETED_STAY_REFUSED = severalRefuse("memories");

/** What to do in place of deleting a memory, or a profile section, that is only wrong. */
export const EDIT_INSTEAD = "To correct a wrong value, edit it instead.";

/** The trace of the tombstone a delete of one version wrote (`DELETE_VERSION_TRACE` in
 *  server/memory/domain/delete_marks.py). */
const DELETE_VERSION_TRACE = "memory.delete_version:";

/** Whether a deleted row's trace says its delete refused the text. False says nothing:
 *  memory.delete and memory.clear refuse the text too and leave no mark in the trace, as
 *  an expiry leaves none; the list's `restore_refused` tells for those. */
export function deleteRefusedText(sourceTrace: string | undefined): boolean {
  return !!sourceTrace?.startsWith(DELETE_VERSION_TRACE);
}

/** A deleted row's line, after its time: its text is refused. */
export const REFUSED_LINE = "its text is refused, so it cannot be restored";
/** Why that row's Restore is unavailable. */
export const RESTORE_REFUSED = "Its text is refused, so it cannot be restored.";
/** After the days left to restore a row that neither the list nor its trace marks. */
export const UNLESS_REFUSED = ", unless its text is refused";
/** Recently deleted with no row. */
export const NONE_DELETED = "A deleted memory can be restored from here for 14 days, unless its text is refused.";

/** Whether a restore failed because the row's text is refused, by a delete or by an erasure
 *  (422 `VALIDATION_FAILED`, reason `forgotten`). The code is part of the match: a restore
 *  checks the blacklist first, and that refusal (422 `BLACKLISTED`) carries its pattern's
 *  own `reason`, which is free text. */
export function restoreRefused(err: unknown): boolean {
  return err instanceof ApiError && err.code === "VALIDATION_FAILED" && err.detail.reason === "forgotten";
}

/** The notice of a restore a refusal stopped. */
export const restoreRefusedText = (key: string) => `${key} was not restored: its text is refused.`;
