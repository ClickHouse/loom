import { ApiError, getNamespace, type MyNamespaceEntry } from "../api";
import { isCollectionName, reachableNamespaces } from "./namespace";
import { hasPlatformAdminClaim } from "./role";
import { useStore } from "./state";

/** namespace.get's answer for `namespace` as a token row (`reachedNamespaces` in the store);
 *  null when not found, deleted or refused (403/404); any other failure rejects. */
export async function platformReachRow(org: string, namespace: string): Promise<MyNamespaceEntry | null> {
  try {
    const info = await getNamespace({ org, namespace });
    if (!info?.active) return null;
    return {
      namespace,
      role: "jwt",
      kind: info.kind,
      visibility: info.visibility ?? "private",
      description: info.description,
      joined_at: null,
      is_new: false,
    };
  } catch (e) {
    if (e instanceof ApiError && (e.status === 403 || e.status === 404)) return null;
    throw e;
  }
}

/** A platform admin's boot: a link no claim or active grant opens (a pending request's too)
 *  reads namespace.get first, and so does the saved pick behind no link or a denied one.
 *  Answers whether the link opens. */
export async function reachAtBoot(
  org: string,
  linked: string | null,
  saved: string | null,
  readable: boolean,
  claims: readonly string[],
  known: readonly MyNamespaceEntry[],
): Promise<boolean> {
  // The role can go while namespace.get is out (another tab's sign-in): then nothing opens.
  const stillAdmin = () => hasPlatformAdminClaim(useStore.getState().whoami);
  const reachRow = async (ns: string) => {
    const row = await platformReachRow(org, ns);
    if (row) useStore.getState().addReachedNamespace(row);
    return row !== null && stillAdmin();
  };
  if (linked !== null && !readable) {
    // fail-quiet: the server answers each read of the link
    readable = await reachRow(linked).catch(stillAdmin);
    if (!readable) useStore.getState().setReachRefused(linked);
  }
  if (
    !readable &&
    saved &&
    saved !== linked &&
    !isCollectionName(saved) &&
    !reachableNamespaces(claims, known).has(saved) && // the landing rule's own test
    stillAdmin()
  ) {
    await reachRow(saved).catch(() => undefined); // a saved pick without a row is passed over
  }
  return readable;
}
