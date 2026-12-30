import type { MineRows, MyNamespaceEntry } from "../api";
import { rowRole } from "./role";
import { currentMine, forgetShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";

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
    const previous = now.myNamespaces as MineRows | null;
    if (previous && !rows.token_roles_read) {
      // A partial answer must drop old grants without turning a denial into a claim.
      const denied = new Set(previous.denied);
      for (const entry of previous) {
        if (rowRole(whoami, entry, previous) === "none") denied.add(entry.namespace);
      }
      if (denied.size) rows.denied = denied;
    }
    now.setMyNamespaces(rows);
  }
  return rows;
}
