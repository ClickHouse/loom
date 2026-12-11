/**
 * A source worker's status words in the dashboard's sentences: how a registration's last
 * turn ended (`worker.status` on its list entry) and what a preview or a registration
 * answered. Pure: no I/O, no React.
 */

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
