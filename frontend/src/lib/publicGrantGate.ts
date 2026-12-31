// Who may add a grant readable outside the org, and why the control is disabled for anyone
// else. Kept apart from role.ts, which the boot chunk holds. `orgWideAdmin` also gates the
// org settings the server keeps to `authz.org_reach`.
import type { WhoAmI } from "../api";
import { administersOrg } from "./role";

/** The org-wide view (`authz.org_reach`), as whoami answers it for the token's org
 *  (`org_reach`): never a platform admin's token, a scoped, delegated or acting-for one, or a
 *  third-party client's session. With sign-in off the server checks no caller. A public grant
 *  and a group on a restricted repository take it. */
export function orgWideAdmin(whoami: WhoAmI | null): boolean {
  if (!whoami) return false;
  return whoami.authenticated ? !!whoami.org_reach : administersOrg(whoami);
}

/** Whether the caller may add a public grant (`grants.create` of `public` on a collection,
 *  `public` in a repository's `audience_grants`): an admin of the target who holds the
 *  org-wide view (`orgWideAdmin`). The server stays the guard and answers anyone else 403. */
export function publicGrantAllowed(whoami: WhoAmI | null, adminOnTarget: boolean): boolean {
  return adminOnTarget && orgWideAdmin(whoami);
}

/** Why a repository's public grant is disabled for a caller `publicGrantAllowed` refuses. */
export const PUBLIC_REPO_REASON =
  "Only a maintainer of this repository who is also an org admin can make it readable outside the org.";
/** Why a collection's public grant is disabled for a caller `publicGrantAllowed` refuses. */
export const PUBLIC_COLLECTION_REASON =
  "Only a collection admin who is also an org admin can grant readable outside the org.";
