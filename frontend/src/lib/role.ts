import type { MineRows, MyNamespaceEntry, WhoAmI } from "../api";
import { isCollectionName } from "./namespace";
import type { HeldRole, NamespaceRole } from "./namespaceRole";

/**
 * Who may see admin surfaces.
 *
 * Different questions, because the server answers them differently. Each
 * admin surface uses the one its op is gated on, not a local copy:
 *
 * - `hasAdminClaim`: the flat roles the server counts reach ADMIN, the flat role a
 *   registry op's gate counts (`server/auth/authz.py::check_authorized`). It opens
 *   no `/v1/admin/*` route: those want ORG_ADMIN or PLATFORM_ADMIN.
 * - `hasOrgAdminClaim`: the flat roles the server counts reach ORG_ADMIN. Beside the org
 *   match (`administersOrgOf`), the claim alone is what the org-wide ops need:
 *   `admin.users`, `ops.health` and `claim_release` require ORG_ADMIN (a PLATFORM_ADMIN
 *   claim counts for nothing there), as does `org_admin_router` in
 *   `server/insights/app/admin_routes.py`. An ADMIN claim does not reach it. An
 *   `audit.list` or `cost.summary` that names no namespace reads the org whole only where
 *   `context.reads_every_namespace` admits the token: `readsOrgWhole`. org.owner.set and
 *   grants.create of a platform grant need more: `holdsOrgAdmin`.
 * - `administersOrgOf`: `hasOrgAdminClaim` on a token of the page's org
 *   (`authz.org_admin_of`), the gate on an ORG_ADMIN op that names no namespace.
 * - `hasPlatformAdminClaim`: the flat roles the server counts hold PLATFORM_ADMIN, the gate on the
 *   deployment-wide `/v1/admin/*` routes (`admin_routes.py::require_admin`:
 *   `workers.status`, `settings.*`; `/v1/admin/models`).
 * - `readsOrg`: the server admits the token past its claim and grants in its own org
 *   (whoami's `reads_org`); links and the picker reach those namespaces (`lib/ownReach.ts`).
 * - `listsOrgNamespaces`: `readsOrg` on an org_admin claim: the server reads the token's org
 *   whole for it, and `namespace.list` lists that org's namespaces. `listsOrgNamespacesOf`:
 *   the same in the org a page acts in, on a token of that org.
 * - `canAdministerOrgs`: that, on a server with auth on, the gate on the org ops.
 * - `adminRoleLabel`: the role the account menu names, "Platform admin" or "Org admin".
 * - `adminEverywhere`: an admin claim read as admin on every namespace the dashboard shows —
 *   a platform admin claim, or `hasAdminClaim` on a token the server admits past its claim
 *   (`readsOrg`), but not on a delegated token, whose claim the gate caps at its creator's
 *   live grants. Any other admin claim is read per namespace, as a writer claim is
 *   (`rowRole`): the gate counts it only where the token names the namespace, and caps it
 *   at a grant held there.
 * - `adminOn`: that claim on one namespace, which is every one but a namespace the token
 *   names under a claim below org admin, and a collection, which no claim below platform
 *   admin reaches.
 * - `heldRole`: the caller's role on one namespace — the gate's own answer on its row from
 *   `namespace.list_mine`, else an admin claim that reaches it (`adminOn`), else what the
 *   row answers (`rowRole`).
 * - `isNamespaceAdmin`: that role on the current namespace is `admin`.
 *   Registry ops gate on the grant, so a password-login user whose token
 *   carries WRITER but who owns the namespace is still its admin.
 * - Gates only lazy pages read live in `lib/namespaceUpdate.ts`, out of the boot chunk:
 *   `hasWriterClaim`, `holdsAdminGrant` (the rule for a screen that read the namespace's
 *   own grant list, `grants.list`), `roleOnRepository` (a repository's Access tab and
 *   members dialog), `roleOnRow` (a list_mine row's role, a repository's own for a row of
 *   kind `code`), `canSeeReads` (the Audit log's Reads tab), `canEditGuide`,
 *   `administersNamespace` and `canUpdateNamespace` (a namespace's settings), the
 *   restricted gate's misses, `canCallOn` (an op on one repository row's namespace),
 *   `holdsOrgAdmin` (an org admin's own token of the org, as whoami's `org_reach` answers
 *   `authz.org_reach`: who makes and removes the org's org admins, changes its owner address
 *   and its platform grants, and deletes the org), `orgWideAdmin` (that token, or the single
 *   user with sign-in off: the other controls of ops that check `authz.org_reach`) and
 *   `readsOrgWhole` (whether the server reads the org whole for the caller, as an org-wide
 *   `audit.list` or `cost.summary` is scoped).
 *
 * An `org_admin` claim administers every standard namespace of its org
 * (`server/auth/authz.py::org_reach`); a restricted namespace keeps its own gate
 * (`restrictedMisses` in `lib/namespaceUpdate.ts`), and a repository its maintainers.
 *
 * Each claim check reads the roles the server counts (`wieldedRoles`), not the roles as
 * minted: a `platform_admin` the token does not wield (a scoped or delegated token, or
 * one from a third-party client's sign-in) counts as nothing, so it opens no surface; a
 * sign-in carries the person's member role beside it.
 *
 * `LOOM_AUTH_REQUIRED=false` (whoami says `authenticated: false` for the
 * server's single user, `authOffWhoami`) means the operator is the user: admin.
 * `mine === null` means the grants read failed or hasn't happened; that is
 * "unknown", not "no access", so the drawer stays as it was rather than
 * vanishing on a transient failure. So is a list that did not read a scoped or
 * delegated token's own role on its rows (`tokenRolesUnread`).
 */

// platform_admin is the deployment's operations role: it counts at no tenant check
// (`AuthorizationClaims.has_role`), so it is in neither admin set.
const ADMIN_CLAIMS = new Set(["admin", "org_admin"]);
const ORG_ADMIN_CLAIMS = new Set(["org_admin"]);
const PLATFORM_ADMIN_CLAIMS = new Set(["platform_admin"]);

/** The roles every server check counts: whoami's `wielded_roles`, the minted `roles` less a
 *  `platform_admin` the token does not wield (`AuthorizationClaims.wielded_roles`). An older
 *  replica answers without the field, and then the minted `roles` decide, as that replica's
 *  own dashboard reads them: the server still checks every call, so this only chooses what
 *  is offered. */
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

/** An admin claim the dashboard reads as admin on every namespace it shows. Auth off is one,
 *  and so is `hasAdminClaim` on a token that is not delegated and that the server admits
 *  past what its claim names and its grants (`readsOrg`: an org admin's
 *  own reach, or a flat `*` claim; a `*` claim of a lower role has that reach too, so both
 *  are asked). A flat admin claim over named namespaces is not one: the gate counts it only
 *  where the token names the namespace and caps it at a grant its subject holds there
 *  (`authz.claim_cap`), and elsewhere the grant decides. Nor is a delegated token's, which
 *  the gate caps at its creator's live grants (`authz._check_delegated`). Their role is read
 *  per namespace, from list_mine's row (`rowRole`), as `canCallOn` reads a repository row's
 *  `my_role`. One namespace asks `adminOn`. Not seen here, and left to the server: a token's
 *  `ns_write` bounds what it writes. */
export function adminEverywhere(whoami: WhoAmI | null): boolean {
  if (!whoami) return false;
  if (!whoami.authenticated) return true;
  if (whoami.delegated) return false;
  return hasAdminClaim(whoami) && readsOrg(whoami);
}

/** The token claims `*` without naming `namespace`: no grant row caps its claim there
 *  (`authz.claim_cap` caps only a namespace the token names). */
export function starOnly(whoami: WhoAmI, namespace: string): boolean {
  const named = whoami.namespaces ?? [];
  return named.includes("*") && !named.includes(namespace);
}

/** `adminEverywhere` on one namespace, as the gate admits the claim there. On a namespace
 *  the token names, a claim below org admin is capped at the grant its subject holds
 *  (`authz.claim_cap`), so list_mine's row decides (`rowRole`); an org admin's own reach is
 *  capped by no row (`authz._reach_covers_registry`), and auth off checks nothing. A
 *  collection is reached only through grants (`server/auth/sharing.py`): no claim and no
 *  org admin's reach covers one. The reach covers no repository either, which the pages
 *  that show one read apart (`roleOnRepository` in `lib/namespaceUpdate.ts`). */
export function adminOn(whoami: WhoAmI | null, namespace: string): boolean {
  if (!adminEverywhere(whoami)) return false;
  if (isCollectionName(namespace)) return !whoami?.authenticated;
  return hasOrgAdminClaim(whoami) || !whoami?.namespaces?.includes(namespace);
}

/** A token whose role on each namespace is its own, which list_mine answers as `token_role` on
 *  every active row: one scoped per namespace (`ns_roles`) or delegated. A grant row names the
 *  person's role, not the token's; `needsRole` names the role such a token acts as. */
export function rolePerRow(whoami: WhoAmI): boolean {
  return !!whoami.authenticated && (!!whoami.ns_roles || !!whoami.delegated);
}

/** The token's flat claim as a role on a namespace it covers, as the server counts it
 *  (`wieldedRoles`): an admin or org admin claim reaches ADMIN there. */
function flatClaim(whoami: WhoAmI): NamespaceRole | null {
  const roles = wieldedRoles(whoami).map((r) => r.toLowerCase());
  if (roles.some((r) => ADMIN_CLAIMS.has(r))) return "admin";
  if (roles.includes("writer")) return "writer";
  if (roles.includes("viewer")) return "viewer";
  return null;
}

/** What a list_mine row answers for the caller's role on its namespace: a role, `"none"`
 *  (the server answered that the token holds no role there, which ranks below viewer and
 *  offers no control) or null (unknown: the list did not say, and the server decides).
 *  - A pending row answers nothing.
 *  - `token_role`, the gate's answer for the token there, where it is given.
 *  - A row the tab added (`added`), which list_mine did not answer, never says `"none"`:
 *    the flat claim where a `*` claim covers the namespace (`star` below), and unknown
 *    under an org admin's own reach, which `adminOn` reads where it covers one.
 *  - A row the gate is asked about (`asks_token_role`: a claim-only `jwt` row, and every
 *    active row of a token whose role is its own, `rolePerRow`) without one: `"none"` in a
 *    list that read the token's roles (`mine`'s `token_roles_read`), as on a restricted
 *    namespace the claim names with no direct grant. In a list that did not read them (a
 *    failed read, an older replica's): the flat claim on a `jwt` row, admin included, which
 *    the server honours on a namespace the claim names (`authz.check_authorized`), and
 *    unknown for a token whose role is its own, since a grant row names the subject's role,
 *    which the token's can be below.
 *  - A flat token's grant row: the grant's role, which the gate caps the claim at on a
 *    namespace the token names (`authz.claim_cap`) and goes by alone on one a claim over
 *    named namespaces does not name. Under a `*` claim that does not name it (`starOnly`),
 *    the higher of the claim and the grant, since the gate admits either, but on a
 *    collection, which only a grant reaches (`server/auth/sharing.py`).
 *  Not seen here, and left to the server: a token's `ns_write`; a restricted namespace
 *  under a `*` claim, which no `*` claim reads; and an org admin's own reach above a lower
 *  direct grant on a restricted namespace, where the gate goes by the grant: the row
 *  carries no classification, so the dashboard cannot tell, and `heldRole` reads the
 *  reach. */
export function rowRole(whoami: WhoAmI, row: MyNamespaceEntry, mine: readonly MyNamespaceEntry[]): HeldRole | null {
  if ((mine as MineRows).denied?.has(row.namespace)) return "none";
  if (row.status === "pending") return null;
  if (row.token_role) return row.token_role;
  const own = rolePerRow(whoami);
  const claim = own ? null : flatClaim(whoami);
  if ((mine as MineRows).grantOnly?.has(row.namespace)) {
    // A restricted namespace requires both the token role and a direct grant.
    if (!claim || row.added || row.role === "jwt") return "none";
    return claim === "viewer" || row.role === "admin" ? claim : row.role;
  }
  // The claim's role where a `*` claim covers the row's namespace.
  const star = starOnly(whoami, row.namespace) && !isCollectionName(row.namespace) ? claim : null;
  if (row.added) return star;
  if (own || row.role === "jwt") return (mine as MineRows).token_roles_read ? "none" : claim;
  return star === "admin" || (star && row.role === "viewer") ? star : row.role;
}

export function hasOrgAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, ORG_ADMIN_CLAIMS);
}

export function hasPlatformAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, PLATFORM_ADMIN_CLAIMS);
}

/** The server admits the token in its own org past what its claim names and its grants
 *  (whoami's `reads_org`): an org admin's own reach, or a `*` claim. A link to a namespace
 *  no claim or grant names then asks `namespace.get` (`lib/ownReach.ts`) rather than
 *  opening the no-access page. */
export function readsOrg(whoami: WhoAmI | null): boolean {
  if (!whoami?.authenticated) return false;
  return !!whoami.reads_org;
}

/** An org admin of the token's own org (`authz.org_admin_of`): a token of `*` that holds
 *  org_admin administers no org. */
export function administersOrg(whoami: WhoAmI | null): boolean {
  return hasOrgAdminClaim(whoami) && whoami?.org !== "*";
}

/** An org admin of `org` (`authz.org_admin_of`), the gate on an ORG_ADMIN op that names no
 *  namespace: a token of that org itself, never an org admin of another org, a platform
 *  admin in an org it opened included. */
export function administersOrgOf(whoami: WhoAmI | null, org: string): boolean {
  return administersOrg(whoami) && whoami?.org === org;
}

/** An org_admin claim the server admits past its claim in the token's own org (whoami's
 *  `reads_org`): an org admin's own reach there (`authz.org_reach`), or a flat `*` claim,
 *  which covers every standard namespace at org_admin. The server reads that org whole for
 *  it (`context.reads_every_namespace`); `namespace.list` (`authz.org_admin_of`) lists the
 *  org's namespaces for it, and it opens each standard one with no grant, so the picker
 *  lists them and a pick waits for list_mine before it becomes the server-side default
 *  (`savePick`). Never a `*` claim below org_admin, a delegated or scoped token, an org
 *  admin's acting-for token or third-party session without a flat `*` claim, nor sign-in
 *  off, whose picker lists the single user's namespaces. */
export function listsOrgNamespaces(whoami: WhoAmI | null): boolean {
  return readsOrg(whoami) && hasOrgAdminClaim(whoami);
}

/** `listsOrgNamespaces` in `org`, the org a page acts in: a token of that org, never a
 *  platform admin in an org it opened, whatever it administers in its own. */
export function listsOrgNamespacesOf(whoami: WhoAmI | null, org: string): boolean {
  return listsOrgNamespaces(whoami) && whoami?.org === org;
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

/** list_mine did not read the role of a token whose role on each row is its own
 *  (`rolePerRow`): `token_roles_read` is false where the gate could not answer and absent
 *  from an older replica. Every row's `token_role` is then null, which is "unknown", as a
 *  list not read at all is, not "no role". */
export function tokenRolesUnread(whoami: WhoAmI, mine: readonly MyNamespaceEntry[]): boolean {
  return rolePerRow(whoami) && !(mine as MineRows).token_roles_read;
}

/** The caller's role on `namespace`, from list_mine's rows (`mine`, null while unread) and
 *  the claim. The gate's own answer on the namespace's row wins: its `token_role`, or no
 *  role (`"none"`), as on a restricted namespace an org admin's token names with no direct
 *  grant. Then an admin claim that reaches the namespace (`adminOn`), then what else the
 *  row answers (`rowRole`); null where none of them says. */
export function heldRole(whoami: WhoAmI, mine: readonly MyNamespaceEntry[] | null, namespace: string): HeldRole | null {
  const row = mine?.find((m) => m.namespace === namespace);
  if (!row && (mine as MineRows | null)?.denied?.has(namespace)) return "none";
  const held = mine && row ? rowRole(whoami, row, mine) : null;
  if (held && (held === "none" || row?.token_role || (mine as MineRows).grantOnly?.has(namespace))) return held;
  return adminOn(whoami, namespace) ? "admin" : held;
}

// An unverified replacement sign-in has no roles to offer. Its empty map
// must be distinct from a signed token with its own per-namespace roles.
export const checkingRoles: Record<string, string> = Object.freeze({});

export function isNamespaceAdmin(whoami: WhoAmI | null, mine: MyNamespaceEntry[] | null, namespace: string): boolean {
  if (!whoami || whoami.ns_roles === checkingRoles) return false;
  const held = heldRole(whoami, mine, namespace);
  return held ? held === "admin" : mine === null || tokenRolesUnread(whoami, mine);
}
