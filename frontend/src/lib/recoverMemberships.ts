import type { MyNamespaceEntry } from "../api";
import { rolePerRow } from "./role";
import { keepRoleLimits } from "./namespaceRole";
import { reachRow } from "./ownReach";
import { currentMine, forgetShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";

/** A fresh read by the picker or a retry also refreshes the roles other panels use.
 *  A change of account, scope or grants while it was pending makes its answer stale. */
export async function recoverMemberships(org: string): Promise<MyNamespaceEntry[]> {
  const { identity, whoami } = useStore.getState();
  const request = sharedMine(org);
  const rows = await request;
  const { reachRefused } = useStore.getState();
  // A direct grant describes the person. A wildcard token can still be
  // refused on the same restricted namespace even with that grant.
  const grant = reachRefused && rows.find((r) => r.namespace === reachRefused);
  const confirmed =
    whoami &&
    identity?.org === org &&
    grant &&
    grant.status === "active" &&
    !grant.added &&
    grant.role !== "jwt" &&
    !grant.token_role &&
    !rolePerRow(whoami) &&
    currentMine(org, request) &&
    useStore.getState().whoami === whoami
      ? await reachRow(org, grant.namespace).catch(() => null)
      : null;
  const now = useStore.getState();
  const current = currentMine(org, request);
  if (
    now.identity !== identity ||
    now.whoami !== whoami ||
    now.reachRefused !== reachRefused ||
    now.sessionExpired ||
    !current
  ) {
    // The next picker must not reuse an answer superseded by a newer list.
    if (current) forgetShared(`mine:${org}`);
    throw new Error("The membership check is out of date.");
  }
  if (whoami && identity?.org === org && now.myNamespaces !== rows) {
    keepRoleLimits(org, whoami, rows, confirmed?.namespace);
    now.setMyNamespaces(rows);
  }
  return rows;
}
