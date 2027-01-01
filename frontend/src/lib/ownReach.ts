import {
  ApiError,
  getNamespace,
  listOrgNamespaces,
  type MineRows,
  type MyNamespaceEntry,
  type OrgNamespace,
  type WhoAmI,
} from "../api";
import { isCollectionName, landableClaims, reachableNamespaces, sameAnswer } from "./namespace";
import { readsEveryNamespace, readsEveryNamespaceOf, readsOrg, readsOrgOf, rolePerRow, rowRole } from "./role";
import { shared } from "./sharedReads";
import { useStore } from "./state";

/** A confirmed standard namespace can use the renewed claim alone or
 *  needs a live grant. An unknown classification lifts no prior limit. */
export function standardMemoryAccess(org: string, who: WhoAmI, row: MyNamespaceEntry): "claim" | "grant" | undefined {
  if (
    !who.authenticated ||
    rolePerRow(who) ||
    row.restricted !== false ||
    (row.kind ?? "memory") !== "memory" ||
    isCollectionName(row.namespace)
  )
    return;
  if (who.org !== org) return;
  if (readsEveryNamespace(who)) return "claim";
  if (!readsOrg(who)) return "grant";
  // A token-only row answers the wildcard role only outside named claims.
  return row.added && rowRole(who, row, []) !== null ? "claim" : "grant";
}

/** namespace.get's answer for `namespace` as a token row (`reachedNamespaces` in the store),
 *  marked as one list_mine did not answer (`added`); null when not found, deleted or refused
 *  (403/404); any other failure rejects. */
export async function reachRow(org: string, namespace: string): Promise<MyNamespaceEntry | null> {
  try {
    const info = await getNamespace({ org, namespace });
    if (!info?.active) return null;
    return {
      restricted: info.classification === "restricted" ? true : info.classification === "standard" ? false : undefined,
      namespace,
      role: "jwt",
      kind: info.kind,
      visibility: info.visibility ?? "private",
      description: info.description,
      joined_at: null,
      is_new: false,
      added: true,
    };
  } catch (e) {
    if (e instanceof ApiError && (e.status === 403 || e.status === 404)) return null;
    throw e;
  }
}

/** The boot of a token the server admits past its claim and grants in `org` (`readsOrgOf`):
 *  `linked`, a link no claim or active grant opens (a pending request's too), reads
 *  namespace.get first, and so does `saved`, a saved pick the landing rule would pass over,
 *  while the link stays denied. Answers whether the link opens. */
export async function reachAtBoot(org: string, linked: string | null, saved: string | null): Promise<boolean> {
  let readable = false;
  // The reach can go while namespace.get is out (another tab's sign-in): then nothing opens.
  const { whoami } = useStore.getState();
  const stillReaches = () => useStore.getState().whoami === whoami && readsOrgOf(whoami, org);
  if (!stillReaches()) return false;
  const opens = async (ns: string) => {
    const row = await reachRow(org, ns);
    if (row && stillReaches()) useStore.getState().addReachedNamespace(row);
    return row !== null && stillReaches();
  };
  if (linked !== null) {
    // fail-quiet: the server answers each read of the link
    readable = await opens(linked).catch(stillReaches);
    if (!readable && stillReaches()) useStore.getState().setReachRefused(linked);
  }
  const mine = useStore.getState().myNamespaces;
  if (
    !readable &&
    saved &&
    saved !== linked &&
    stillReaches() &&
    mine &&
    !isCollectionName(saved) &&
    !reachableNamespaces(landableClaims(whoami?.namespaces ?? [], mine), mine).has(saved)
  ) {
    await opens(saved).catch(() => undefined); // a saved pick without a row is passed over
  }
  return readable;
}

/** The org's memory namespaces an org admin manages (`namespace.list`, one
 *  page), shared by the boot's picker rows and Namespaces in your org for 30 s. A repository
 *  is its maintainers' (an org admin's reach covers none), a collection opens in the
 *  Library, and the other kinds are reference data or someone's own: none is listed. */
export function sharedOrgNamespaces(org: string): Promise<{ rows: OrgNamespace[]; truncated: boolean }> {
  // ponytail: namespace.list filters by tag, not kind, so the other kinds spend the
  // 2,000-row page too; a kind filter on the op lifts that ceiling.
  return shared(`org-namespaces:${org}`, 30_000, () =>
    listOrgNamespaces(org).then((r) => ({
      // A restricted namespace is read through a grant, never the reach: list_mine lists it.
      rows: r.rows.filter((n) => (n.kind || "memory") === "memory" && n.classification !== "restricted"),
      truncated: r.truncated,
    })),
  );
}

/** An org admin's org namespaces as token rows in the store's `orgNamespaces`, which the
 *  picker lists, each marked as one list_mine did not answer (`added`). Fail-quiet: without
 *  the list, links still open through `reachAtBoot`. */
export async function reachOrg(org: string): Promise<void> {
  const { whoami } = useStore.getState();
  if (!readsEveryNamespaceOf(whoami, org)) return;
  const listed = await sharedOrgNamespaces(org).catch(() => null);
  const now = useStore.getState();
  if (!listed || now.whoami !== whoami) return;
  // A previously restricted grant stays capped until we know this namespace is standard.
  const rows: MineRows | null = now.myNamespaces;
  if (now.identity?.org === org && !now.sessionExpired && rows?.grantOnly?.size) {
    const grantOnly = new Set(rows.grantOnly);
    for (const n of listed.rows) {
      if (n.classification === "standard" && n.namespace !== now.reachRefused) grantOnly.delete(n.namespace);
    }
    // Only the role limit changed. A picker or retry can still be waiting for this membership list.
    if (grantOnly.size !== rows.grantOnly.size)
      useStore.setState({ myNamespaces: Object.assign(sameAnswer(rows, [...rows]), { grantOnly }) });
  }
  now.setOrgNamespaces(
    listed.rows.map((n) => ({
      namespace: n.namespace,
      // A picker retry may read this sign-in's direct grants after the org list arrives.
      restricted: n.classification === "standard" ? false : undefined,
      role: "jwt",
      kind: "memory",
      visibility: n.visibility,
      description: n.description,
      joined_at: null,
      is_new: false,
      added: true,
    })),
  );
}
