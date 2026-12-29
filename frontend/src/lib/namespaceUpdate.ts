import {
  isAuthDisabled,
  isProxyMode,
  storedToken,
  type CodeRepoSummary,
  type MyNamespaceEntry,
  type NamespaceInfo,
  type WhoAmI,
} from "../api";
import { RANK, allows } from "./canCall";
import {
  adminEverywhere,
  adminOn,
  canAdministerOrgs,
  claimIn,
  hasAdminClaim,
  hasOrgAdminClaim,
  hasOwnReach,
  hasPlatformAdminClaim,
  isNamespaceAdmin,
  rolePerRow,
  rowRole,
  starOnly,
  tokenRolesUnread,
  wieldedRoles,
} from "./role";
import { PAGE_OP_MIN_ROLE, loadingLine, roleGap, rolesUnseen, unreadLine } from "./callReason";
import { roleOnNamespace, serverDecides, type HeldRole, type NamespaceRoleRead } from "./namespaceRole";
import { andList } from "./format";
import { WILDCARD_NAMESPACE, isPersonalCollection, roleWord } from "./namespace";
import { isServiceSubject } from "./grantSubject";

// Apart from role.ts and canCall.ts, which the boot chunk holds: only lazy pages ask (the
// settings dialog, Spending, Users, the Audit log, a repository's Access tab, its card's
// verbs and Refresh now), so these gates stay out of it.

/** How the caller's token stands to a grant row on `ns` (`authz.claim_cap`). `claimed`: the
 *  token names `ns`, and a row there caps all it reaches. `uncapped`: it may reach what no row
 *  of its own caps, which the dashboard cannot see: platform authority (a platform admin reads
 *  a restricted repository), a `*` claim that does not name `ns` (none reads a restricted
 *  namespace), or a service account's (an `sa:` subject), which reads through its creator's
 *  live grant: a delegated token always (`authz._check_delegated`; every one a client holds
 *  has such a subject), and an account that inherits its creator's grants wherever its own
 *  row grants nothing live (`authz._grant_role`), which no token shows. The server reads a
 *  creator for no other subject, so a person's token is capped whatever its `sa` claim says
 *  (`loom mint-token` sets it unless told otherwise). */
export function claimStanding(whoami: WhoAmI | null, ns: string): { claimed: boolean; uncapped: boolean } {
  const unseen = hasPlatformAdminClaim(whoami) || isServiceSubject(whoami?.subject);
  const named = whoami?.namespaces ?? [];
  const names = named.includes(ns);
  return { claimed: !unseen && names, uncapped: unseen || (!names && named.includes(WILDCARD_NAMESPACE)) };
}

/** What withdrawing a request leaves: a member keeps the role they hold, and anyone else had
 *  only the request. A token that names the namespace stays capped by the withdrawn row, which
 *  goes unsaid on a repository: one readable by its org admits the token before any row caps
 *  it. A repository's admins are its maintainers. */
export const withdrawWords = ({ held, claimed = false, kind }: { held: boolean; claimed?: boolean; kind?: string }) => {
  const admin = roleWord(kind, "admin");
  return held
    ? `Keeps your current access; the request just leaves the ${admin} queue.`
    : `The ${admin}s stop seeing it.${claimed && kind !== "code" ? " Your token's access here does not come back: the withdrawn request still caps it." : ""} You can ask again any time.`;
};

/** Whether the caller administers some namespace of the org, which the Audit log's Reads tab
 *  is shown on: `audit.reads` answers each admin the receipts of the namespaces it
 *  administers, whichever is current. An org admin claim, an admin claim read as admin
 *  everywhere, or an admin row on any namespace list_mine names (`rowRole`); while list_mine
 *  or the token's roles are unread (`mine` null, `tokenRolesUnread`), shown, and the server
 *  decides. */
export function canSeeReads(whoami: WhoAmI | null, mine: MyNamespaceEntry[] | null): boolean {
  if (hasOrgAdminClaim(whoami) || adminEverywhere(whoami)) return true;
  if (!whoami) return false;
  if (mine === null || tokenRolesUnread(whoami, mine)) return true;
  return mine.some((row) => rowRole(whoami, row, mine) === "admin");
}

const WRITER_CLAIMS = new Set(["writer", "admin", "org_admin", "platform_admin"]);

/** The flat claim reaches WRITER: what an op authorized for the org (`skip_namespace_authz`)
 *  at WRITER checks before its handler reads any grant. */
export function hasWriterClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, WRITER_CLAIMS);
}

/** `adminOn` holds on `namespace` of `org` by an org or platform admin's own reach alone: no
 *  `*` claim of the token covers it. A `*` claim covers the namespaces of the token's own
 *  org, and of every org on a token of `*` (`AuthorizationClaims.can_access`), so it covers
 *  none of another org a platform admin opened. That reach covers no repository
 *  (`authz._reach_covers`), so on one the rows decide, beside a platform admin's read of
 *  every repository (`authz._platform_repository_read`). Auth off checks nothing. */
function reachAlone(whoami: WhoAmI | null, namespace: string, org: string): boolean {
  if (!whoami?.authenticated || !adminOn(whoami, namespace)) return false;
  return !((whoami.org === org || whoami.org === "*") && starOnly(whoami, namespace));
}

/** The caller's role on a repository's `namespace` of `org`, for the screens that manage its
 *  readers (its Access tab, its members dialog): `roleOnNamespace`, but never by an org or
 *  platform admin's own reach (`reachAlone`). There list_mine's row decides (`rowRole`),
 *  and no row is unknown, except for a platform admin, who reads every repository
 *  (`authz._platform_repository_read`) and so holds viewer where the rows, once read,
 *  say nothing of it. A row's "none" is the gate's own answer to that read, and stays. */
export function roleOnRepository(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  namespace: string,
  org: string,
): HeldRole | null {
  if (!whoami || !reachAlone(whoami, namespace, org)) return roleOnNamespace(whoami, mine, namespace);
  const row = mine?.find((m) => m.namespace === namespace);
  // No `*` claim covers the repository here: the row is read without the claim's names,
  // which `rowRole` reads for a `*` claim alone.
  const held = mine && row ? rowRole({ ...whoami, namespaces: [] }, row, mine) : null;
  return mine && held === null && hasPlatformAdminClaim(whoami) ? "viewer" : held;
}

/** The caller's role on the namespace of a list_mine `row` of `org`: a repository's own
 *  (`roleOnRepository`) for a row of kind `code`, else `roleOnNamespace`. A list of the
 *  namespaces the caller administers reads each row through it (the Audit log's Reads
 *  filter, Health's Sources, a tracker's read namespaces). */
export function roleOnRow(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  row: Pick<MyNamespaceEntry, "namespace" | "kind">,
  org: string,
): HeldRole | null {
  return row.kind === "code"
    ? roleOnRepository(whoami, mine, row.namespace, org)
    : roleOnNamespace(whoami, mine, row.namespace);
}

/** The caller administers `namespace`, whose own grant list (`grants.list`) the screen read,
 *  rather than `namespace.list_mine`: an admin claim that reaches the namespace (`adminOn`),
 *  or an active admin grant row. That list does not carry the role a token holds by its
 *  claim, which the gate checks, so `held`, its role there from list_mine
 *  (`roleOnNamespace`), counts in its place: alone for a scoped or delegated token
 *  (`rolePerRow`), and for a flat admin claim on a namespace the token names where its
 *  subject holds no grant row to cap it (`claimDecides`). On a repository, named by its org
 *  (`repositoryOrg`), an org or platform admin's own reach counts for nothing
 *  (`reachAlone`), and `held` is its role without that reach (`roleOnRepository`). */
export function holdsAdminGrant(
  whoami: WhoAmI | null,
  grant: { role: string; status?: "active" | "pending" } | undefined,
  held: HeldRole | null,
  namespace: string,
  repositoryOrg?: string,
): boolean {
  const byReach = repositoryOrg !== undefined && reachAlone(whoami, namespace, repositoryOrg);
  if (adminOn(whoami, namespace) && !byReach) return true;
  if (whoami && rolePerRow(whoami)) return held === "admin";
  if (grant?.role === "admin" && grant.status !== "pending") return true;
  return claimDecides(whoami, grant) && held === "admin";
}

/** An org admin's own token of `org` that holds org_admin itself (`authz.holds_org_admin`):
 *  the gate admits it to the ops that administer access (`grants.*`) on every namespace of
 *  its org but a personal collection, a repository included (`authz._administers_access`),
 *  and to no other admin op where its reach does not cover the namespace. A platform admin
 *  claim ranks above org_admin and is not one. whoami does not tell a `*` claim on a token
 *  its principal does not use itself from that reach: the server refuses it. */
export function administersAccess(whoami: WhoAmI | null, org: string): boolean {
  return hasOwnReach(whoami) && whoami?.org === org && !!whoami.roles?.some((r) => r.toLowerCase() === "org_admin");
}

/** A flat admin claim with no grant row of its subject in the namespace's list (`grant`:
 *  none, or list_mine's claim-only `jwt` row): the claim alone decides its role there. An
 *  active or pending row of any role caps it, so a role list_mine read before that row
 *  changed counts for nothing. The list answers no revoked row, which caps the claim too
 *  (`authz.claim_cap`): there the role list_mine read stands until it is read again, and
 *  the server refuses the call. */
function claimDecides(whoami: WhoAmI | null, grant: { role: string } | undefined): boolean {
  return (!grant || grant.role === "jwt") && !!whoami && !rolePerRow(whoami) && hasAdminClaim(whoami);
}

/** Why `holdsAdminGrant` cannot say yet whether a flat admin claim administers `namespace`:
 *  its claim alone decides there (`claimDecides`) and the role it holds by it is not known
 *  (`roleGap`: list_mine still being read or unread, or the server's to decide). Null where
 *  a grant row or a known role decides. `name` is what the line calls the place, `approver`
 *  who approves a request to join it. */
export function claimGap(
  whoami: WhoAmI | null,
  grant: { role: string } | undefined,
  read: NamespaceRoleRead,
  namespace: string,
  name: string = namespace,
  approver?: string,
): string | null {
  return claimDecides(whoami, grant) ? roleGap(read, whoami, namespace, name, approver) : null;
}

/** A platform admin, or an org admin of `org`, on a server with auth on. */
export function canChangeOrgAdmins(whoami: WhoAmI | null, org: string): boolean {
  return canAdministerOrgs(whoami) || (!!whoami?.authenticated && whoami.org === org && hasOrgAdminClaim(whoami));
}

/** Whether `whoami` is an org admin's own token of `org`, which org.owner.set and
 *  grants.create of a platform grant require (`authz.holds_org_admin`). It reads the minted
 *  `roles`: `hasOrgAdminClaim` reads `wieldedRoles`, which a platform admin's token also
 *  passes. A scoped or delegated token never passes. */
export function holdsOrgAdmin(whoami: WhoAmI | null, org: string): boolean {
  if (!whoami?.authenticated || whoami.org !== org || whoami.delegated || whoami.ns_roles) return false;
  return (whoami.roles ?? []).some((r) => r.toLowerCase() === "org_admin");
}

/** Whether the caller may write the namespace's guide: a known writer or admin, never a
 *  personal collection; an unknown role reads. */
export function canEditGuide(role: HeldRole | null, namespace: string): boolean {
  return (role === "writer" || role === "admin") && !isPersonalCollection(namespace);
}

/** What a restricted namespace's gate (`server/auth/authz.py::_check_restricted`) finds
 *  missing for the caller at `role` (admin unless said): a token of the namespace's own org
 *  (`*` is no org), a token that names the namespace (`*` does not), a flat claim reaching
 *  `role`, and a direct, active grant reaching it (not one inherited through a creator).
 *  Empty when the gate admits; auth off admits all. whoami lists a token's `ns_roles` but
 *  not its `ns_write` or its creator's grant: a token with no flat roles (one scoped per
 *  namespace) has a role here the client cannot fully see, so it is `unseen`, never `claim`,
 *  and the gate stays shut on the client. */
export type RestrictedMiss = "org" | "name" | "claim" | "unseen" | "grant";

export function restrictedMisses(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  { org, namespace }: { org: string; namespace: string },
  role: "writer" | "admin" = "admin",
): RestrictedMiss[] {
  if (whoami && !whoami.authenticated) return [];
  const grant = mine?.find((m) => m.namespace === namespace);
  const misses: RestrictedMiss[] = [];
  if (whoami?.org !== org) misses.push("org");
  if (!whoami?.namespaces?.includes(namespace)) misses.push("name");
  if (rolesUnseen(whoami)) misses.push("unseen");
  else if (!(role === "admin" ? hasAdminClaim(whoami) : hasWriterClaim(whoami))) misses.push("claim");
  const reaches = !!grant && grant.role !== "jwt" && allows(role, grant.role);
  if (!(reaches && grant.status !== "pending" && !grant.inherited)) misses.push("grant");
  return misses;
}

// Matches server.identity.app.namespace_autoregister.AUTO_REGISTER_TAG.
export const AUTO_REGISTER_TAG = "auto-registered";

/** Whether the caller administers the namespace of `row`, as the ops behind its settings
 *  ask (`namespace.register`'s update path, `namespace.delete`). A restricted row goes by
 *  its own gate (`restrictedMisses`). A repository (a row of kind `code`) goes by the
 *  repository's own role (`roleOnRepository`): an org or platform admin's own reach covers
 *  none, neither op administers access, and a role not known there is not admin. Any other
 *  row goes by `isNamespaceAdmin`. */
export function administersNamespace(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  scope: { org: string; namespace: string },
  row: Pick<NamespaceInfo, "classification" | "kind"> | null,
): boolean {
  const { org, namespace } = scope;
  if (row?.classification === "restricted") return restrictedMisses(whoami, mine, scope).length === 0;
  if (row?.kind === "code") return roleOnRepository(whoami, mine, namespace, org) === "admin";
  return isNamespaceAdmin(whoami, mine, namespace);
}

/** Whether the caller may change the settings of the namespace of `row`: whoever
 *  administers it (`administersNamespace`), and off a restricted row the owner a first
 *  write named, by the server's answer, which ends once someone joins. The settings
 *  dialog, the cost cap and the reminder inbox ask it. */
export function canUpdateNamespace(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  scope: { org: string; namespace: string },
  row: Pick<NamespaceInfo, "classification" | "kind" | "completes_registration"> | null,
): boolean {
  if (administersNamespace(whoami, mine, scope, row)) return true;
  return row?.classification !== "restricted" && !!row?.completes_registration;
}

/** What the owner a first write named may do there, for its settings and its row. */
export const ownerSetupLine = (namespace: string): string =>
  `You created ${namespace} by saving to it. You can change its settings until someone else joins.`;

/** Who owns the namespace, for its settings: the caller as the owner a first write named,
 *  who changes them without an admin grant until someone joins; the owner named; or none. */
export function ownerLine(
  row: Pick<NamespaceInfo, "owner_email" | "tags" | "completes_registration">,
  namespace: string,
): string {
  if (row.completes_registration) return ownerSetupLine(namespace);
  if (row.owner_email) return `Owner: ${row.owner_email}`;
  const anyAdmin = "An admin of this namespace or of the org can change its settings and choose who manages it.";
  return row.tags.includes(AUTO_REGISTER_TAG)
    ? `No owner: the first write that created it named no person. ${anyAdmin}`
    : `No owner. ${anyAdmin}`;
}

/**
 * Why a restricted namespace's gate refuses the caller, from what `restrictedMisses` finds
 * missing: the token's parts, the direct grant, or both; with neither, the token is scoped
 * per namespace and the server decides. `what` names the thing changed ("its settings");
 * `claimRole` is the flat claim the gate asked for (admin unless said).
 */
function restrictedLine(
  misses: RestrictedMiss[],
  {
    org,
    namespace,
    name,
    adminWord,
    what,
    claimRole = "admin",
  }: { org: string; namespace: string; name: string; adminWord: string; what: string; claimRole?: "writer" | "admin" },
): string {
  const tokenMisses = [
    misses.includes("org") ? `be of ${org}` : null,
    misses.includes("name") ? `name ${namespace}` : null,
    misses.includes("claim") ? `carry ${claimRole === "admin" ? "an admin" : "a writer"} claim` : null,
  ].filter((p): p is string => p !== null);
  if (misses.includes("grant"))
    return tokenMisses.length
      ? `To change ${what}, your token must ${andList(tokenMisses)}, and you need a direct ${adminWord} grant on ${name}.`
      : `Changing ${what} needs a direct ${adminWord} grant on ${name}.`;
  return tokenMisses.length ? `To change ${what}, your token must ${andList(tokenMisses)}.` : serverDecides(name);
}

/**
 * Why a restricted namespace's gate refuses the caller at `role`, or null when it admits: the
 * loading or unread line while its grant rows are out (`useGrantRows`), else `restrictedLine`
 * from what `restrictedMisses` finds missing. `name` is what the lines call the place.
 */
export function restrictedReason(
  grants: { rows: MyNamespaceEntry[] | null; loading: boolean },
  whoami: WhoAmI | null,
  scope: { org: string; namespace: string },
  wording: { name: string; adminWord: string; what: string; role?: "writer" | "admin" },
): string | null {
  // Auth off admits all, with no grant rows to wait for.
  if (whoami?.authenticated === false) return null;
  if (grants.loading || !whoami) return loadingLine(wording.name, scope.namespace);
  if (grants.rows === null) return unreadLine(false, wording.name);
  const role = wording.role ?? "admin";
  const misses = restrictedMisses(whoami, grants.rows, scope, role);
  if (misses.length === 0) return null;
  return restrictedLine(misses, { ...scope, ...wording, claimRole: role });
}

// The flat claims, lowercased: org and platform admin reach no more than admin here.
export const CLAIM_RANK: Record<string, number> = { ...RANK, org_admin: RANK.admin, platform_admin: RANK.admin };

/** The ops `canCallOn` answers: the card's namespace-gated verbs, its Check documents and
 *  its audience grants. */
export type RowOp = Extract<
  keyof typeof PAGE_OP_MIN_ROLE,
  | "knowledge.inspect"
  | "knowledge.add"
  | "knowledge.delete"
  | "knowledge.source.add"
  | "knowledge.source.check"
  | "knowledge.source.rotate"
  | "knowledge.source.remove"
  | "knowledge.source.sync_now"
  | "knowledge.source.set_rules"
  | "code.repo.set_documents"
  | "code.repo.set_access"
>;

/** The fields of a `code.repos` row that `canCallOn` reads. */
export type RepoRow = Pick<CodeRepoSummary, "org" | "namespace" | "my_role" | "my_status" | "classification">;

/**
 * Whether the caller may call `op` on the namespace of one `code.repos` row, by the rule
 * `server/auth/authz.py::check_authorized` applies, from the token's claims and the
 * row's `my_role` (the caller's grant there, else, on a row that is not restricted, an
 * inheriting service account's creator's; a delegated token's creator's within its claim)
 * and `my_status` (from the caller's own rows):
 * - auth off with no bearer: the server checks nothing. With a stored token or the
 *   proxy's header, or before whoami has loaded, the claims are unknown here, so only
 *   the grant counts and a restricted namespace offers nothing;
 * - a delegated token (whoami's `delegated`): `my_role` is already the role its gate
 *   admits, so that alone counts;
 * - a restricted namespace (`_check_restricted`): a token of its org naming it, a claim
 *   reaching the op's role, and a grant reaching it too. No claim widens it;
 * - otherwise a grant that reaches the role, or a claim that does on a token covering
 *   the namespace (named, or `*`); a token naming a namespace where its subject holds a
 *   grant or a request is held to that grant (`claim_cap`).
 * It cannot follow what whoami and the row do not carry: per-namespace token roles,
 * `ns_write`, a revoked grant row that still caps a claim, the restricted
 * kill switch and grants under other alias spellings. The server stays the authority.
 */
export function canCallOn(op: RowOp, row: RepoRow, whoami: WhoAmI | null): boolean {
  const bearer = isProxyMode() || !!storedToken();
  if (isAuthDisabled() && !bearer) return true;
  const min = RANK[PAGE_OP_MIN_ROLE[op]];
  const granted = allows(PAGE_OP_MIN_ROLE[op], row.my_role || null);
  if (!whoami || isAuthDisabled()) return row.classification !== "restricted" && granted;
  if (whoami.delegated) return granted;
  const claim = Math.max(0, ...wieldedRoles(whoami).map((r) => CLAIM_RANK[r.toLowerCase()] ?? 0));
  const namespaces = whoami.namespaces ?? [];
  const inOrg = whoami.org === "*" || whoami.org === row.org;
  const named = inOrg && namespaces.includes(row.namespace);
  if (row.classification === "restricted") return whoami.org === row.org && named && claim >= min && granted;
  const covered = inOrg && (named || namespaces.includes("*"));
  const capped = named && (row.my_status === "member" || row.my_status === "pending");
  return granted || (covered && !capped && claim >= min);
}
