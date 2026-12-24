/**
 * A source worker's status words in the dashboard's sentences: how a registration's last
 * turn ended (`worker.status` on its list entry), what a preview, a registration, the
 * accounts list, a disconnect, a read of what a server supports, a listing of an
 * account's resources, the profile list or an approval answered, and how a connection of
 * the person's own account ended. With them, the words of the modes a profile is read in.
 * Pure: no I/O, no React.
 */

/** How a sentence names each mode a worker profile is read in. A map, so a mode that
 *  happens to name an object member has no words. */
export const WORKER_MODE_WORDS = new Map([
  ["live", "live reads"],
  ["snapshot", "snapshots"],
  ["selected_refresh", "scheduled refreshes"],
]);

/** A mode's words as a control's label; a mode this dashboard does not know is shown as sent. */
export function workerModeLabel(mode: string): string {
  const words = WORKER_MODE_WORDS.get(mode);
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : mode;
}

// A map, so a word that happens to name an object member has no sentence.
const STATUS_WORDS = new Map([
  ["ok", "Synced"],
  ["", "Not synced yet"],
  ["denied", "Access was denied at the source"],
  ["reconnect", "Needs reconnecting: disconnect, then connect your account again."],
  ["owner_unavailable", "The owner's account is unavailable"],
  ["unavailable", "The source worker is unavailable"],
  ["overloaded", "The source worker is busy: it is tried again"],
  ["timeout", "The source worker did not answer in time"],
  ["unsupported", "The source worker cannot read a selected resource"],
  ["stale", "The source changed, or the preview expired: preview again."],
  ["name_taken", "That name is taken in this place."],
]);

/** The sentence for a status word; a word this dashboard does not know is shown as sent. */
export function workerStatusWords(status: string): string {
  return STATUS_WORDS.get(status) ?? status;
}

// What the accounts list or a disconnect answered instead of `ok`: Loom's own refusal, not
// the source's.
const ACCOUNT_STATUS_WORDS = new Map([
  ["denied", "You cannot manage worker accounts in this collection."],
  ["overloaded", "Loom was busy and changed nothing: try again."],
]);

/** The sentence for an accounts op's status; any other word as `workerStatusWords` words it. */
export function workerAccountStatusWords(status: string): string {
  return ACCOUNT_STATUS_WORDS.get(status) ?? workerStatusWords(status);
}

// What the profile list or an approval answered instead of `ok`. `denied` is Loom's own
// refusal, of the read or of the change. `unavailable` is about the deployment, which has
// no routes file, and not about one worker's turn, as `workerStatusWords` reads it. A
// stale change is tried again with the button that sent it, Save or Revoke.
const APPROVAL_DENIED = {
  list: "You cannot approve worker profiles in this collection.",
  change: "Loom refused the change and stored nothing.",
};
const APPROVAL_STATUS_WORDS = new Map([
  ["stale", "This approval changed since it was shown. Check it and try again."],
  ["unavailable", "This deployment provisions no source workers."],
]);

/** The sentence for a status of the profile list (`list`) or of an approval's change
 *  (`change`). Any other word is shown as sent: the sentences of `workerStatusWords` are
 *  about a registration's turn, which neither call is. */
export function workerApprovalStatusWords(status: string, call: "list" | "change"): string {
  if (status === "denied") return APPROVAL_DENIED[call];
  return APPROVAL_STATUS_WORDS.get(status) ?? status;
}

// What a read of what a server supports answered instead of `ok`: a refusal is about the
// account asked for, `unsupported` is an answer the worker could not read, and only the
// person asks a busy worker again.
const CAPABILITY_STATUS_WORDS = new Map([
  ["denied", "Not available for this account"],
  ["unsupported", "This server's answer could not be read."],
  ["overloaded", "The source worker is busy: try again."],
]);

/** The sentence for that read's status; any other word as `workerStatusWords` words it. */
export function workerCapabilityStatusWords(status: string): string {
  return CAPABILITY_STATUS_WORDS.get(status) ?? workerStatusWords(status);
}

/** The sentence for a status of a listing or a search of an account's resources. A server
 *  lists, is searched, or both, so `unsupported` says which way is left; any other word
 *  reads as for what a server supports: the refusal is about the account asked for, and
 *  only the person asks a busy worker again. */
export function workerResourcesStatusWords(status: string, searched: boolean): string {
  if (status !== "unsupported") return workerCapabilityStatusWords(status);
  return searched
    ? "This server cannot be searched. Clear the box to see its list, or type the ids."
    : "This server does not list its resources. Search for them, or type the ids.";
}

// How a connection of the person's own account ended, as the page the authorization
// server returns to hands it to the Sources section (`?worker_account=`).
const ACCOUNT_WORDS = new Map([
  ["connected", "Your account is connected."],
  ["declined", "You declined; nothing was connected."],
  ["unavailable", "The account could not be connected."],
]);

/** The sentence for a returned connection's word; "" for any other value. */
export function workerAccountWords(word: string): string {
  return ACCOUNT_WORDS.get(word) ?? "";
}
