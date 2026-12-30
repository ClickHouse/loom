import type { MineRows, MyNamespaceEntry, WhoAmI } from "../api";
import { rolePerRow, rowRole } from "./role";
import { currentMine, forgetShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";

// A panel can be the first to get a role after boot failed. Keep restrictions
// for that sign-in even when the shared request expires. Never reuse its grants.
const limits = new WeakMap<WhoAmI, { org: string; names: ReadonlySet<string> }>();

function restricted(who: WhoAmI, rows: MineRows): Set<string> {
  const names = new Set(rows.denied);
  for (const row of rows) {
    if (rowRole(who, row, rows) === "none" || row.token_role === "viewer" || row.token_role === "writer") {
      names.add(row.namespace);
    }
  }
  return names;
}

/** Only a new answer for this namespace can lift an earlier restriction.
 *  A list can be complete and still omit a formerly listed namespace. */
export function keepRoleLimits(org: string, who: WhoAmI, rows: MineRows) {
  const now = useStore.getState();
  if (now.whoami !== who || now.identity?.org !== org || now.sessionExpired) return;
  const prior = limits.get(who);
  const blocked = now.myNamespaces ? restricted(who, now.myNamespaces) : new Set(prior?.org === org ? prior.names : []);
  for (const row of rows) {
    if (row.added || row.status === "pending") continue;
    const direct = row.role !== "jwt" && !rolePerRow(who) && rows.token_roles_read !== false;
    if (row.token_role || direct) blocked.delete(row.namespace);
  }
  if (blocked.size) rows.denied = blocked;
  limits.set(who, { org, names: restricted(who, rows) });
}

/** A fresh read by the picker or a retry also refreshes the roles other panels use.
 *  A change of account, scope or grants while it was pending makes its answer stale. */
export async function recoverMemberships(org: string): Promise<MyNamespaceEntry[]> {
  const { identity, whoami } = useStore.getState();
  const request = sharedMine(org);
  const rows = await request;
  const now = useStore.getState();
  const current = currentMine(org, request);
  if (now.identity !== identity || now.whoami !== whoami || now.sessionExpired || !current) {
    // The next picker must not reuse an answer superseded by a newer list.
    if (current) forgetShared(`mine:${org}`);
    throw new Error("The membership check is out of date.");
  }
  if (whoami && identity?.org === org && now.myNamespaces !== rows) {
    keepRoleLimits(org, whoami, rows);
    now.setMyNamespaces(rows);
  }
  return rows;
}
