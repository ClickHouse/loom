// Only the key and the initial read are needed on every sign-in.

/** localStorage key of the waiting list behind the "approved by …" toast, one per org and
 *  subject: one person may hold an account in more than one org, and a request in one is
 *  decided only by that org's membership list. A join that waits adds its request
 *  (`joinMembership` in lib/membership.ts); a withdraw or a leave that ended one drops it. The
 *  App bootstrap settles it against `namespace.list_mine` on the next visit (`settleWaiting`).
 *  The format lives in users' browsers: changing it orphans every recorded request. */
export function pendingKey(subject: string | undefined, org: string): string {
  return `loom_pending_v2_${encodeURIComponent(org)}/${encodeURIComponent(subject || "")}`;
}

/** The waiting list under `key`, or null where localStorage is blocked or the list unreadable. */
export function readWaiting(key: string): string[] | null {
  try {
    return JSON.parse(localStorage.getItem(key) || "[]");
  } catch {
    return null;
  }
}
