import { cancelNamespaceRequest, leaveNamespace } from "../api";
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

// The boot writes every request still waiting, of any kind, so every call that ends one goes
// through here: an entry left behind reads a grant made later as that request's approval.

/** Withdraws the caller's own request on `ns` (`namespace.cancel_request`) and drops it from
 *  the waiting list when the server withdrew one. With none withdrawn the entry stays, so a
 *  request approved meanwhile is still announced. */
export async function withdrawRequest(org: string, ns: string): ReturnType<typeof cancelNamespaceRequest> {
  const out = await cancelNamespaceRequest(org, ns);
  if (out.cancelled) editPending(org, (entries) => without(entries, ns));
  return out;
}

/** Leaves `ns` (`namespace.leave`). A leave revokes the grant and the request for a higher
 *  role it carries, so the entry is dropped when the server says the caller left. */
export async function leaveMembership(org: string, ns: string): ReturnType<typeof leaveNamespace> {
  const out = await leaveNamespace(org, ns);
  if (out.left) editPending(org, (entries) => without(entries, ns));
  return out;
}
