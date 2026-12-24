import type { MineRows, MyNamespaceEntry, WhoAmI } from "../api";
import type { NamespaceRole } from "./namespaceRole";

/**
 * Who may see admin surfaces.
 *
 * Different questions, because the server answers them differently. Each
 * admin surface uses the one its op is gated on, not a local copy:
 *
 * - `hasAdminClaim`: the flat roles the server counts reach ADMIN, the flat role a
 *   registry op's gate counts (`server/auth/authz.py::check_authorized`). It opens
 *   no `/v1/admin/*` route: those want ORG_ADMIN or PLATFORM_ADMIN.
 * - `hasOrgAdminClaim`: the flat roles the server counts reach ORG_ADMIN. The org-wide ops gate
 *   here: `admin.users`, `ops.health` and `claim_release` require ORG_ADMIN
 *   (hierarchical, so PLATFORM_ADMIN too), as does `org_admin_router` in
 *   `server/insights/app/admin_routes.py`, and `resolve_org_scope` widens
 *   `audit.list` / `cost.summary` to the whole org only at ORG_ADMIN. An ADMIN
 *   claim does not reach it.
 * - `hasPlatformAdminClaim`: the flat roles the server counts hold PLATFORM_ADMIN, the gate on the
 *   deployment-wide `/v1/admin/*` routes (`admin_routes.py::require_admin`:
 *   `workers.status`, `settings.*`; `/v1/admin/models`).
 * - `readsOrg`: the server admits the token past its claim and grants in its own org
 *   (whoami's `reads_org`); links and the picker reach those namespaces (`lib/ownReach.ts`).
 * - `canAdministerOrgs`: that, on a server with auth on, the gate on the org ops.
 * - `adminRoleLabel`: the role the account menu names, "Platform admin" or "Org admin".
 * - `adminEverywhere`: an admin claim read as admin on every namespace the dashboard shows —
 *   a platform admin claim, or `hasAdminClaim` on a token the server admits past its claim
 *   (`readsOrg`), but not on a delegated token, whose claim the gate caps at its creator's
 *   live grants. Any other admin claim is read per namespace, as a writer claim is
 *   (`rowRole`): the gate counts it only where the token names the namespace, and caps it
 *   at a grant held there.
 * - `isNamespaceAdmin`: the caller is admin on the current namespace — an
 *   admin claim that reaches every namespace, or an active row from `namespace.list_mine`
 *   whose role there is `admin` (`rowRole`).
 *   Registry ops gate on the grant, so a password-login user whose token
 *   carries WRITER but who owns the namespace is still its admin.
 * - Gates only lazy pages read live in `lib/namespaceUpdate.ts`, out of the boot chunk:
 *   `hasWriterClaim`, `holdsAdminGrant` (the rule for a screen that read the namespace's own
 *   grant list, `grants.list`), `canSeeReads` (the Audit log's Reads tab), `canEditGuide`,
 *   `canUpdateNamespace`, the restricted gate's misses, `canCallOn` (an op on one repository
 *   row's namespace) and `canChangeOrgAdmins` (who makes and removes an org's org admins: a
 *   platform admin, or an org admin of that org,
 *   `server/identity/app/org_admin_changes.py`).
 *
 * An `org_admin` claim administers every standard namespace of its org
 * (`server/auth/authz.py::org_reach`); a restricted namespace keeps its own gate
 * (`restrictedMisses` in `lib/namespaceUpdate.ts`), and a repository its maintainers.
 *
 * Each claim check reads the roles the server counts (`wieldedRoles`), not the roles as
 * minted: a `platform_admin` the token does not wield (a scoped or delegated token, or
 * one from a third-party client's sign-in) counts as `writer`, so it opens no surface
 * above that.
 *
 * `LOOM_AUTH_REQUIRED=false` (whoami says `authenticated: false` for the
 * server's single user, `authOffWhoami`) means the operator is the user: admin.
 * `mine === null` means the grants read failed or hasn't happened; that is
 * "unknown", not "no access", so the drawer stays as it was rather than
 * vanishing on a transient failure. So is a list that could not read a scoped or
 * delegated token's own role on its rows (`tokenRolesUnread`).
 */

const ADMIN_CLAIMS = new Set(["admin", "org_admin", "platform_admin"]);
const ORG_ADMIN_CLAIMS = new Set(["org_admin", "platform_admin"]);
const PLATFORM_ADMIN_CLAIMS = new Set(["platform_admin"]);

/** The roles every server check counts: whoami's `wielded_roles`, the minted `roles` with a
 *  `platform_admin` the token does not wield counted as `writer`
 *  (`AuthorizationClaims.wielded_roles`). An older replica answers without the field, and
 *  then the minted `roles` decide, as that replica's own dashboard reads them: the server
 *  still checks every call, so this only chooses what is offered. */
export function wieldedRoles(whoami: Pick<WhoAmI, "roles" | "wielded_roles">): string[] {
  return whoami.wielded_roles ?? whoami.roles ?? [];
}

/** Whether the flat roles the server counts hold one of `claims`; auth off holds them all. */
export function claimIn(whoami: WhoAmI | null, claims: ReadonlySet<string>): boolean {
  if (!whoami) return false;
  if (!whoami.authenticated) return true;
  return wieldedRoles(whoami).some((r) => claims.has(r.toLowerCase()));
}

export function hasAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, ADMIN_CLAIMS);
}

/** An admin claim the dashboard reads as admin on every namespace it shows. Auth off is one.
 *  On a token that is not delegated, so is a platform admin claim, whose reach covers every
 *  org (`authz.platform_reach`), the one opened in this tab too (`lib/openedOrg.ts`), where
 *  `reads_org` answers for the token's own org alone; and so is `hasAdminClaim` on a token
 *  the server admits past what its claim names and its grants (`readsOrg`: an org admin's
 *  own reach, or a flat `*` claim; a `*` claim of a lower role has that reach too, so both
 *  are asked). A flat admin claim over named namespaces is not one: the gate counts it only
 *  where the token names the namespace and caps it at a grant its subject holds there
 *  (`authz.claim_cap`), and elsewhere the grant decides. Nor is a delegated token's, which
 *  the gate caps at its creator's live grants (`authz._check_delegated`). Their role is read
 *  per namespace, from list_mine's row (`rowRole`), as `canCallOn` reads a repository row's
 *  `my_role`. Not seen here, and left to the server: a `*` claim's token that also names a
 *  namespace is capped there at a grant its subject holds, and a token's `ns_write` bounds
 *  what it writes. */
export function adminEverywhere(whoami: WhoAmI | null): boolean {
  if (!whoami) return false;
  if (!whoami.authenticated) return true;
  if (whoami.delegated) return false;
  return hasPlatformAdminClaim(whoami) || (hasAdminClaim(whoami) && readsOrg(whoami));
}

/** A token whose role on each namespace is its own, which list_mine answers as `token_role` on
 *  every active row: one scoped per namespace (`ns_roles`) or delegated. A grant row names the
 *  person's role, not the token's; `needsRole` names the role such a token acts as. */
export function rolePerRow(whoami: WhoAmI): boolean {
  return !!whoami.authenticated && (!!whoami.ns_roles || !!whoami.delegated);
}

/** The token's flat claim as a role on a namespace it covers, as the server counts it
 *  (`wieldedRoles`): an org or platform admin claim reaches ADMIN there. */
function flatClaim(whoami: WhoAmI): NamespaceRole | null {
  const roles = wieldedRoles(whoami).map((r) => r.toLowerCase());
  if (roles.some((r) => ADMIN_CLAIMS.has(r))) return "admin";
  if (roles.includes("writer")) return "writer";
  if (roles.includes("viewer")) return "viewer";
  return null;
}

/** The role a list_mine row gives the caller on its namespace: the gate's answer for the
 *  token there (`token_role`) where it is given; for a token whose role is its own on every
 *  row (`rolePerRow`), none without it (the gate admits it at no role there, or could not
 *  answer), since a grant row names the subject's role, which the token's can be below; on a
 *  claim-only row (`jwt`) without one, the flat claim, admin included, which the server
 *  honours on a namespace the claim reaches (`authz.check_authorized`); else the grant row's
 *  role, which the gate caps the claim at on a namespace the token names
 *  (`authz.claim_cap`) and goes by alone on one a claim over named namespaces does not
 *  name. A pending row gives none. Not told apart here, and left to the server: a `jwt` row
 *  the gate answered with no role, as on a restricted namespace the claim names, from one
 *  it was not asked about (`lib/ownReach.ts` adds such a row to the list); and a `*` claim
 *  below admin over a lower grant row, which reads the grant where the gate admits the
 *  claim: `callReason` says the server decides there (`starReaches`). */
export function rowRole(whoami: WhoAmI, row: MyNamespaceEntry): NamespaceRole | null {
  if (row.status === "pending") return null;
  if (row.token_role) return row.token_role;
  if (rolePerRow(whoami)) return null;
  return row.role === "jwt" ? flatClaim(whoami) : row.role;
}

export function hasOrgAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, ORG_ADMIN_CLAIMS);
}

export function hasPlatformAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, PLATFORM_ADMIN_CLAIMS);
}

/** The server admits the token in its own org past what its claim names and its grants
 *  (whoami's `reads_org`): an org or platform admin's own reach, or a `*` claim. A link to a
 *  namespace no claim or grant names then asks `namespace.get` (`lib/ownReach.ts`) rather
 *  than opening the no-access page. An older replica answers without the field, and then
 *  the platform admin role decides, as that replica's own dashboard does. */
export function readsOrg(whoami: WhoAmI | null): boolean {
  if (!whoami?.authenticated) return false;
  return whoami.reads_org ?? hasPlatformAdminClaim(whoami);
}

/** An org admin of the token's own org, or a platform admin (`authz.org_admin_of`): a token
 *  of `*` that holds org_admin administers no org. */
export function administersOrg(whoami: WhoAmI | null): boolean {
  return hasPlatformAdminClaim(whoami) || (hasOrgAdminClaim(whoami) && whoami?.org !== "*");
}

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

/** An org or platform admin's own reach (`authz.own_reach`), not a `*` claim's: the org's
 *  namespaces are listed for it (`namespace.list`), and its reach decides no step of the
 *  server-side default (`savePick`). */
export function hasOwnReach(whoami: WhoAmI | null): boolean {
  return readsOrg(whoami) && hasOrgAdminClaim(whoami);
}

/** A platform admin on a server with auth on: the org ops (`org.*`) refuse every caller
 *  with auth off, where whoami answers for the server's single user. */
export function canAdministerOrgs(whoami: WhoAmI | null): boolean {
  return !!whoami?.authenticated && hasPlatformAdminClaim(whoami);
}

/** The admin role a signed-in token wields, as the account menu names it. */
export function adminRoleLabel(whoami: WhoAmI | null): "Platform admin" | "Org admin" | null {
  if (!whoami?.authenticated) return null;
  if (hasPlatformAdminClaim(whoami)) return "Platform admin";
  return hasOrgAdminClaim(whoami) ? "Org admin" : null;
}

/** list_mine could not read the role of a token whose role on each row is its own
 *  (`rolePerRow`, `token_roles_read` false): every row's `token_role` is then null, which is
 *  "unknown", as a list not read at all is, not "no role". */
export function tokenRolesUnread(whoami: WhoAmI, mine: readonly MyNamespaceEntry[]): boolean {
  return rolePerRow(whoami) && (mine as MineRows).token_roles_read === false;
}

export function isNamespaceAdmin(whoami: WhoAmI | null, mine: MyNamespaceEntry[] | null, namespace: string): boolean {
  if (adminEverywhere(whoami)) return true;
  if (!whoami) return false;
  if (mine === null || tokenRolesUnread(whoami, mine)) return true;
  const row = mine.find((m) => m.namespace === namespace);
  return !!row && rowRole(whoami, row) === "admin";
}
