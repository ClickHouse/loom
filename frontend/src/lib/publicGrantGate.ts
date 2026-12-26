// Who may add a grant readable outside the org, and why the control is disabled for anyone
// else. Apart from role.ts, which the boot chunk holds: only the Share dialog and a
// repository's card ask.
import type { WhoAmI } from "../api";
import { administersOrg, hasPlatformAdminClaim, rolePerRow } from "./role";

/** The org-wide view (`authz.org_wide_admin`): `administersOrg` on a token its principal uses
 *  itself (`authz.org_reach`), never a scoped or delegated one (`rolePerRow`). A public grant
 *  and a group on a restricted repository take it. */
export function orgWideAdmin(whoami: WhoAmI | null): boolean {
  return administersOrg(whoami) && !(whoami && rolePerRow(whoami));
}

/** Whether the caller may add a public grant (`grants.create` of `public` on a collection,
 *  `public` in a repository's `audience_grants`): an admin of the target who holds the
 *  org-wide view (`orgWideAdmin`), or a platform admin. The server stays the guard and answers
 *  anyone else 403. */
export function publicGrantAllowed(whoami: WhoAmI | null, adminOnTarget: boolean): boolean {
  return hasPlatformAdminClaim(whoami) || (adminOnTarget && orgWideAdmin(whoami));
}

/** Why a repository's public grant is disabled for a caller `publicGrantAllowed` refuses. */
export const PUBLIC_REPO_REASON =
  "Only a maintainer of this repository who is also an org admin, or a platform admin, can make it readable outside the org.";
/** Why a collection's public grant is disabled for a caller `publicGrantAllowed` refuses. */
export const PUBLIC_COLLECTION_REASON =
  "Only a collection admin who is also an org admin, or a platform admin, can grant readable outside the org.";
