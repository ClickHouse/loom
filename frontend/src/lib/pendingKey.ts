import { useStore } from "./state";

/** localStorage key of the pending-join cache behind the "approved by …" toast, one per
 *  org and subject: one person may hold an account in more than one org, and a request in
 *  one is decided only by that org's membership list. Browse adds a pending request to it;
 *  the App bootstrap diffs it against `namespace.list_mine` on the next visit. The format
 *  lives in users' browsers: changing it orphans every cached pending request. */
export function pendingKey(subject: string | undefined, org: string): string {
  return `loom_pending_v2_${encodeURIComponent(org)}/${encodeURIComponent(subject || "")}`;
}

/** Edits the signed-in person's waiting list in `org`. localStorage may be blocked; the list
 *  only feeds a toast. */
function editPending(org: string, edit: (entries: string[]) => string[]): void {
  try {
    const k = pendingKey(useStore.getState().whoami?.subject, org);
    localStorage.setItem(k, JSON.stringify(edit(JSON.parse(localStorage.getItem(k) || "[]"))));
  } catch {
    /* not load-bearing */
  }
}

const without = (entries: string[], ns: string) => entries.filter((e) => e.split("::")[0] !== ns);

/** Records a waiting request for `asked` on `ns`. The server keeps one request per person and
 *  namespace, a second replacing the first, so it replaces any earlier entry for `ns`. */
export function rememberPending(org: string, ns: string, asked: string): void {
  editPending(org, (entries) => [...without(entries, ns), `${ns}::${asked}`]);
}

/** Drops the request on `ns` once withdrawn, so a grant made later is not announced as its
 *  approval. */
export function forgetPending(org: string, ns: string): void {
  editPending(org, (entries) => without(entries, ns));
}
