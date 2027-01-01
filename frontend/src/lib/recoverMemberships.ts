import type { MineRows, MyNamespaceEntry } from "../api";
import { readsEveryNamespace, readsEveryNamespaceOf, rolePerRow } from "./role";
import { sameAnswer } from "./namespace";
import { keepRoleLimits, roleLimits } from "./namespaceRole";
import { reachRow, standardMemoryAccess } from "./ownReach";
import { currentMine, forgetShared, membershipStorageFailures, sharedMine, storageBlocked } from "./sharedReads";
import { pageNamespace, useStore } from "./state";

// A request may read storage directly when preparing its headers.
export function isStorageBlocked(error: unknown): boolean {
  return error === storageBlocked || (error instanceof DOMException && error.name === "SecurityError");
}

// The picker and a retry may share a membership read. Share the checks
// until both the current page and any earlier refusal have answers.
type ReachChecks = Map<string, MyNamespaceEntry | null | undefined>;
const checking = new WeakMap<Promise<MyNamespaceEntry[]>, { key: string; result: Promise<ReachChecks> }>();

function recheck(request: Promise<MyNamespaceEntry[]>, org: string, names: string[]) {
  const key = JSON.stringify(names);
  const pending = checking.get(request);
  if (pending?.key === key) return pending.result;
  const result = Promise.all(
    names.map(async (name) => {
      const row = await reachRow(org, name).catch((error: unknown) => {
        if (isStorageBlocked(error)) {
          if (currentMine(org, request)) forgetShared(`mine:${org}`);
          throw storageBlocked;
        }
        return undefined;
      });
      return [name, row] as const;
    }),
  )
    .then((answers) => new Map(answers))
    .finally(() => {
      if (checking.get(request)?.result === result) checking.delete(request);
    });
  checking.set(request, { key, result });
  return result;
}

/** A fresh read by the picker or a retry also refreshes the roles other panels use.
 *  A change of account, scope or grants while it was pending makes its answer stale. */
export async function recoverMemberships(org: string): Promise<MyNamespaceEntry[]> {
  const { identity, whoami } = useStore.getState();
  const failures = membershipStorageFailures;
  const request = sharedMine(org);
  const rows: MineRows = await request;
  const { reachRefused, myNamespaces } = useStore.getState();
  const linked = pageNamespace();
  const names: string[] = [];
  if (
    whoami &&
    identity?.org === org &&
    !rolePerRow(whoami) &&
    currentMine(org, request) &&
    useStore.getState().whoami === whoami
  ) {
    // A live grant alone cannot reopen a link refused by namespace.get.
    const hasGrant = (name: string) =>
      rows.some((r) => r.namespace === name && r.status === "active" && !r.added && r.role !== "jwt" && !r.token_role);
    if (reachRefused && hasGrant(reachRefused)) names.push(reachRefused);
    // Leaving a refused link can reveal a different namespace with a new grant.
    if (
      linked &&
      linked !== reachRefused &&
      whoami.org === org &&
      !readsEveryNamespace(whoami) &&
      rows !== myNamespaces &&
      rows.token_roles_read !== false &&
      hasGrant(linked) &&
      roleLimits(org, whoami, myNamespaces).has(linked)
    )
      names.push(linked);
  }
  const checks: ReachChecks = names.length ? await recheck(request, org, names) : new Map();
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
    // Storage can fail while we recheck a refused link or read the session one last time.
    throw failures === membershipStorageFailures ? new Error("The membership check is out of date.") : storageBlocked;
  }
  if (whoami && identity?.org === org && (reachRefused || now.myNamespaces !== rows)) {
    // A reach decision can change while list_mine is cached. Preserve
    // the shared answer and give subscribers a new list in that case.
    const checked = reachRefused ? sameAnswer(rows, [...rows]) : rows;
    const standard = new Set<string>();
    if (readsEveryNamespaceOf(whoami, org)) {
      for (const row of now.orgNamespaces) {
        if (row.restricted === false && row.namespace !== reachRefused) standard.add(row.namespace);
      }
    }
    for (const [name, row] of checks) {
      if (row && standardMemoryAccess(org, whoami, row)) standard.add(name);
      if (row === undefined && name === reachRefused) checked.reachUnread = name;
    }
    const confirmed = reachRefused ? checks.get(reachRefused)?.namespace : undefined;
    keepRoleLimits(org, whoami, checked, confirmed, standard);
    if (checks.get(linked) === null) checked.denied = new Set(checked.denied).add(linked);
    now.setMyNamespaces(checked, rows);
    return checked;
  }
  return rows;
}
