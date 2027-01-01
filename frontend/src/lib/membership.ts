// Loaded when a page offers membership requests or a sign-in has a request to check.
import { cancelNamespaceRequest, joinNamespace, leaveNamespace, type MyNamespaceEntry } from "../api";
import { forgetShared } from "./sharedReads";
import { sameAnswer } from "./namespace";
import { useStore } from "./state";
import { pendingKey, readWaiting } from "./waitingRequests";

/** Keep the namespace and role first for older dashboards. A second request for the
 *  same role and a second lookup of its outcome each get a distinct marker. */
const entry = (ns: string, role: string) => `${ns}::${role}`;
const markEntry = (ns: string, role: string, step: "request" | "notice") =>
  `${entry(ns, role)}::${step}::${crypto.getRandomValues(new Uint32Array(3)).join("-")}`;
const namespaceOf = (e: string) => e.split("::")[0];

/** What the boot's check leaves of the waiting list: `waiting`, the entries to write back (the
 *  requests the membership read lists as waiting, filed here or elsewhere), and `ended`, the
 *  recorded requests that no longer wait, whose decision it tells. `before` is the list as the
 *  membership read began (null when unread), `current` the list now and `mine` the read's answer.
 *  A namespace whose entries changed between the two keeps the list's: the answer may predate
 *  a join, withdraw or leave made meanwhile, here or in another tab. */
export function settleWaiting(
  before: string[] | null,
  current: string[],
  mine: MyNamespaceEntry[],
): { waiting: string[]; ended: { namespace: string; asked: string }[] } {
  const was = before ?? current;
  const changed = new Set([...was, ...current].filter((e) => was.includes(e) !== current.includes(e)).map(namespaceOf));
  const waiting = new Set([
    ...mine
      .filter((m) => (m.pending_role || m.status === "pending") && !changed.has(m.namespace))
      .map((m) => {
        const key = entry(m.namespace, m.pending_role || m.role);
        return current.find((e) => e.startsWith(`${key}::request::`)) ?? key;
      }),
    ...current.filter((e) => changed.has(namespaceOf(e))),
  ]);
  const ended = current
    .filter((e) => !waiting.has(e))
    .map((e) => ({ namespace: namespaceOf(e), asked: e.split("::")[1] ?? "" }));
  return { waiting: Array.from(waiting), ended };
}

/** A change in another tab during the module load belongs to the next
 *  check. Read the waiting list again before deciding any request. */
export async function checkRequests(
  org: string,
  subject: string,
  key: string,
  before: string[],
  mine: MyNamespaceEntry[],
  current: () => boolean,
  toast: (message: string, tone: "ok" | "info") => void,
) {
  if (!current()) return;
  const latest = readWaiting(key);
  if (!latest) return;
  const { waiting, ended } = settleWaiting(before, latest, mine);
  // Leave a notice for a reload during the grant read. Its suffix keeps
  // a new request for the same role distinct from the one that ended.
  const notices = ended.flatMap(({ namespace, asked }) => {
    const row = mine.find((m) => m.namespace === namespace && m.status !== "pending" && !m.pending_role);
    if (!row || row.role === "jwt" || row.inherited) return [];
    return [
      {
        namespace,
        role: row.role,
        kind: row.kind,
        asked,
        key: markEntry(namespace, asked, "notice"),
      },
    ];
  });
  localStorage.setItem(key, JSON.stringify([...waiting, ...notices.map((n) => n.key)]));
  if (!notices.length) return;
  const { announceRequests } = await import("./grantPages");
  await announceRequests(org, subject, key, notices, current, toast);
}

/** Edits the signed-in person's waiting list in `org`. localStorage may be blocked; the list
 *  only feeds a toast. */
function editWaiting(org: string, edit: (entries: string[]) => string[]): void {
  try {
    const k = pendingKey(useStore.getState().whoami?.subject, org);
    localStorage.setItem(k, JSON.stringify(edit(JSON.parse(localStorage.getItem(k) || "[]"))));
  } catch {
    /* not load-bearing */
  }
}

const without = (entries: string[], ns: string) => entries.filter((e) => namespaceOf(e) !== ns);

// The boot says how every recorded request was decided and writes back those still waiting, so
// every call that files or ends one goes through here: a request not recorded and decided
// before the next visit is never announced, and an entry left behind reads a grant made later
// as that request's approval.

/** Joins `ns` (`namespace.join`), recording a request that waits for the role it asks. The
 *  server keeps one request per person and namespace, a second replacing the first, so the
 *  entry replaces any earlier one for `ns`. */
export async function joinMembership(
  org: string,
  ns: string,
  opts: Parameters<typeof joinNamespace>[2],
): ReturnType<typeof joinNamespace> {
  const out = await joinNamespace(org, ns, opts);
  forgetShared(`mine:${org}`);
  if (out.status === "pending") {
    const asked = out.requested_role || out.role;
    editWaiting(org, (entries) => [...without(entries, ns), markEntry(ns, asked, "request")]);
  }
  return out;
}

/** Withdraws the caller's own request on `ns` (`namespace.cancel_request`) and drops it from
 *  the waiting list when the server withdrew one. With none withdrawn the entry stays, so a
 *  request approved meanwhile is still announced. */
export async function withdrawRequest(org: string, ns: string): ReturnType<typeof cancelNamespaceRequest> {
  const before = useStore.getState();
  const pending = before.myNamespaces?.find((row) => row.namespace === ns);
  const key = pendingKey(before.whoami?.subject, org);
  const marker = () => {
    const entries = readWaiting(key);
    return Array.isArray(entries) ? entries.find((e) => typeof e === "string" && namespaceOf(e) === ns) : undefined;
  };
  const request = marker();
  const out = await cancelNamespaceRequest(org, ns);
  const now = useStore.getState();
  if (
    now.whoami !== before.whoami &&
    (!before.whoami?.subject ||
      now.whoami?.subject !== before.whoami.subject ||
      now.whoami?.org !== before.whoami.org ||
      now.identity?.org !== org)
  )
    return out;
  forgetShared(`mine:${org}`);
  if (out.cancelled && marker() === request) {
    editWaiting(org, (entries) => without(entries, ns));
    // Browse can have a newer request than the stored list. Drop its older
    // copy too, but leave a request filed during the withdrawal alone.
    const rows = now.myNamespaces;
    const current = rows?.find((r) => r.namespace === ns);
    if (
      now.identity?.org === org &&
      rows &&
      current &&
      pending &&
      (current === pending ||
        (current.pending_since === pending.pending_since &&
          current.pending_role === pending.pending_role &&
          current.status === pending.status &&
          current.role === pending.role))
    ) {
      if (current.status === "pending")
        now.setMyNamespaces(
          sameAnswer(
            rows,
            rows.filter((r) => r !== current),
          ),
        );
      else if (current.pending_role)
        now.setMyNamespaces(
          sameAnswer(
            rows,
            rows.map((r) =>
              r === current ? { ...r, pending_role: null, pending_since: null, pending_admins: [] } : r,
            ),
          ),
        );
    }
  }
  return out;
}

/** Leaves `ns` (`namespace.leave`). A leave revokes the grant and the request for a higher
 *  role it carries, so the entry is dropped when the server says the caller left. */
export async function leaveMembership(org: string, ns: string): ReturnType<typeof leaveNamespace> {
  const out = await leaveNamespace(org, ns);
  forgetShared(`mine:${org}`);
  if (out.left) editWaiting(org, (entries) => without(entries, ns));
  return out;
}
