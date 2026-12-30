import type { MyNamespaceEntry } from "../api";
import { currentMine, forgetShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";

/** A fresh read by the picker or a retry also refreshes the roles other panels use.
 *  A change of account, scope or grants while it was pending makes its answer stale. */
export async function recoverMemberships(org: string): Promise<MyNamespaceEntry[]> {
  const { identity, whoami, myNamespaces } = useStore.getState();
  const request = sharedMine(org);
  const rows = await request;
  const now = useStore.getState();
  const current = currentMine(org, request);
  if (
    now.identity !== identity ||
    now.whoami !== whoami ||
    now.sessionExpired ||
    (now.myNamespaces !== myNamespaces && now.myNamespaces !== rows) ||
    !current
  ) {
    // The next picker must not reuse an answer superseded by a newer list.
    if (current) forgetShared(`mine:${org}`);
    throw new Error("The membership check is out of date.");
  }
  if (whoami && identity?.org === org && now.myNamespaces !== rows) now.setMyNamespaces(rows);
  return rows;
}
