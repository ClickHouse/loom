import { ownsToken, storedToken, type MyNamespaceEntry } from "../api";
import { currentMine, sharedMine } from "./sharedReads";
import { useStore } from "./state";

/** A fresh read by the picker or a retry can fill the gap left by a failed boot.
 *  A change of account, scope or grants while it was pending makes its answer stale. */
export async function recoverMemberships(org: string): Promise<MyNamespaceEntry[]> {
  const { identity, whoami, myNamespaces } = useStore.getState();
  const sent = storedToken();
  const request = sharedMine(org);
  const rows = await request;
  const now = useStore.getState();
  if (
    now.identity !== identity ||
    now.whoami !== whoami ||
    now.sessionExpired ||
    now.myNamespaces !== myNamespaces ||
    storedToken() !== sent ||
    !ownsToken(sent) ||
    !currentMine(org, request)
  ) {
    // The picker must fall back to the current list too.
    throw new Error("The membership check is out of date.");
  }
  if (whoami && identity?.org === org && myNamespaces === null) now.setMyNamespaces(rows);
  return rows;
}
