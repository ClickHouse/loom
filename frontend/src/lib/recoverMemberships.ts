import type { MineRows, MyNamespaceEntry } from "../api";
import { hasOwnReach, rolePerRow } from "./role";
import { sameAnswer } from "./namespace";
import { keepRoleLimits, roleLimits } from "./namespaceRole";
import { reachRow, standardMemoryAccess } from "./ownReach";
import { currentMine, forgetShared, sharedMine } from "./sharedReads";
import { pageNamespace, useStore } from "./state";

// Picker and retry calls that share one membership read must also agree
// on the linked namespace. A later check gets a new reach decision.
const checking = new WeakMap<
  Promise<MyNamespaceEntry[]>,
  { namespace: string; result: Promise<MyNamespaceEntry | null | undefined> }
>();

function recheck(request: Promise<MyNamespaceEntry[]>, org: string, namespace: string) {
  const pending = checking.get(request);
  if (pending?.namespace === namespace) return pending.result;
  const result = reachRow(org, namespace)
    .catch(() => undefined)
    .finally(() => {
      if (checking.get(request)?.result === result) checking.delete(request);
    });
  checking.set(request, { namespace, result });
  return result;
}

/** A fresh read by the picker or a retry also refreshes the roles other panels use.
 *  A change of account, scope or grants while it was pending makes its answer stale. */
export async function recoverMemberships(org: string): Promise<MyNamespaceEntry[]> {
  const { identity, whoami } = useStore.getState();
  const request = sharedMine(org);
  const rows: MineRows = await request;
  const { reachRefused, myNamespaces } = useStore.getState();
  const linked = pageNamespace();
  const check = reachRefused ?? linked;
  // A direct grant describes the person. A wildcard token can still be
  // refused on the same restricted namespace even with that grant.
  const grant = check && rows.find((r) => r.namespace === check);
  const shouldCheck =
    whoami &&
    identity?.org === org &&
    grant &&
    grant.status === "active" &&
    !grant.added &&
    grant.role !== "jwt" &&
    !grant.token_role &&
    !rolePerRow(whoami) &&
    currentMine(org, request) &&
    useStore.getState().whoami === whoami &&
    // A fresh grant can also lift a prior limit on the current page.
    // A partial list cannot settle it, so check once a complete one arrives.
    (reachRefused ||
      (whoami.org === org &&
        !hasOwnReach(whoami) &&
        rows !== myNamespaces &&
        rows.token_roles_read !== false &&
        roleLimits(org, whoami, myNamespaces).has(linked)));
  const confirmed = shouldCheck ? await recheck(request, org, check) : null;
  const now = useStore.getState();
  const current = currentMine(org, request);
  if (
    now.identity !== identity ||
    now.whoami !== whoami ||
    now.reachRefused !== reachRefused ||
    pageNamespace() !== linked ||
    now.sessionExpired ||
    !current
  ) {
    // The next picker must not reuse an answer superseded by a newer list.
    if (current) forgetShared(`mine:${org}`);
    throw new Error("The membership check is out of date.");
  }
  if (whoami && identity?.org === org && (reachRefused || now.myNamespaces !== rows)) {
    // A reach decision can change while list_mine is cached. Preserve
    // the shared answer and give subscribers a new list in that case.
    const checked = reachRefused ? sameAnswer(rows, [...rows]) : rows;
    const standard = new Set<string>();
    if (hasOwnReach(whoami)) {
      for (const row of now.orgNamespaces) {
        if (row.restricted === false && row.namespace !== reachRefused) standard.add(row.namespace);
      }
    }
    if (confirmed && standardMemoryAccess(org, whoami, confirmed)) standard.add(confirmed.namespace);
    keepRoleLimits(org, whoami, checked, confirmed?.namespace, standard);
    // A missing or refused row returns null. A failed check can be retried.
    if (confirmed === undefined && reachRefused) checked.reachUnread = reachRefused;
    if (shouldCheck && confirmed === null) checked.denied = new Set(checked.denied).add(check);
    now.setMyNamespaces(checked, rows);
    return checked;
  }
  return rows;
}
