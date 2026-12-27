import { useEffect, useState } from "react";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { invalidateShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";
import { adminOn, heldRole, rolePerRow } from "./role";
import { repoRoleWord } from "./namespace";

/**
 * The caller's role on one namespace — what the role chip next to ScopeBadge shows and
 * what gates the write CTAs.
 *
 * Sources, in order (`heldRole` in `lib/role.ts`):
 * - the gate's own answer on the namespace's row from `namespace.list_mine`: the role the
 *   server's gate gives the token there (`token_role`), or `"none"` where the gate answered
 *   that it holds no role. It wins over any claim: the gate refuses an org or platform
 *   admin's token on a restricted namespace it names with no direct grant;
 * - auth off (`authenticated: false` for the server's single user, `authOffWhoami`):
 *   the operator is the user — admin everywhere;
 * - a PLATFORM_ADMIN claim the token wields (`wieldedRoles`), or an ADMIN / ORG_ADMIN
 *   claim on a token the server admits past what its claim names and its grants (whoami's
 *   `reads_org`: an org admin's own reach, or a flat `*` claim), on a token that is not
 *   delegated: admin (`adminOn`), but on a namespace the token names under a claim below
 *   org admin, where the gate caps the claim at a grant its subject holds, and on a
 *   collection, which no claim below platform admin reaches. Any other admin claim is
 *   read from the namespace's row, as a writer claim is;
 * - what else the row answers, by `rowRole`: the grant row's role (or a `*` claim's, where
 *   that is higher), or the flat claim on a claim-only row the gate did not answer and on
 *   one the tab added under a `*` claim (`lib/ownReach.ts`);
 * - anything else (list_mine not loaded yet, failed, a pending request, or no row):
 *   `null`, so no gated request is sent and no write is locked. A pending row is unknown
 *   on purpose, whatever the token claims. No row on a named namespace means a revoked
 *   grant caps its claim; no row under a `*` claim is the server's to decide (`ns_write`,
 *   a delegated token's creator grant), which the client cannot see.
 */
export type NamespaceRole = "admin" | "writer" | "viewer";

/** A role the caller is known to hold on a namespace, or `"none"`: the server answered that
 *  the token holds no role there. `"none"` ranks below viewer in every comparison
 *  (`RANK` in `lib/canCall.ts`) and offers no control; an unknown role is `null`. */
export type HeldRole = NamespaceRole | "none";

export const serverDecides = (namespace: string) =>
  `The server decides this token's access to ${namespace}; it does not show here.`;

/** Why a control is unavailable to the caller's role on `name`: the role it needs (`role`),
 *  and what limits it. Every in-page control a role cannot use shows this as its reason
 *  (`ui/Unavailable`) rather than disappearing, and every role gap is put in words here.
 *  - A flat token's role there is its grant's, which an admin can raise.
 *  - A token whose role is its own on each namespace (`rolePerRow`) acts as `held` there,
 *    or holds no role (`"none"`), which its own role and any grant it acts within there
 *    (its subject's, or a delegated token's creator's) limit; the server's refusal says
 *    which binds when the call is made. With `held` unknown (a list that did not read the
 *    token's roles), the server decides.
 *  On a repository (`isCode`) the roles are its words: what a writer op needs is maintainer. */
export function needsRole(
  role: NamespaceRole,
  name: string,
  whoami: WhoAmI | null,
  held: HeldRole | null = null,
  isCode = false,
): string {
  const needs = isCode ? "maintainer" : role;
  if (whoami && rolePerRow(whoami)) {
    if (!held) return serverDecides(name);
    const acts = held === "none" ? "holds no role" : `acts as ${isCode ? repoRoleWord(held) : held}`;
    const limits = "its own role, and any grant it acts within there, limit it";
    return `Needs ${needs} on ${name}. This token ${acts} there: ${limits}.`;
  }
  return `Needs ${needs} on ${name}. ${isCode ? "A maintainer" : "An admin"} of it can grant that.`;
}

/** Why a control or a tab that reads or writes the picked namespace is unavailable with none
 *  picked: its ops require one. */
export const NO_NAMESPACE_PICKED = "No namespace selected. Pick one from the namespace picker in the header.";

export function roleOnNamespace(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  namespace: string,
): HeldRole | null {
  return whoami && namespace ? heldRole(whoami, mine, namespace) : null;
}

/** True unless the role is known to be below writer (viewer, or none): an unknown role
 *  never locks a button. */
export function canWrite(role: HeldRole | null): boolean {
  return role !== "viewer" && role !== "none";
}

// App.tsx stores the bootstrap list_mine in `myNamespaces`; the hook reads that first.
// When it is absent (bootstrap still running, a test, or the read failed) one list_mine
// per org per 30 s is shared by every chip and CTA on the page rather than a request per
// ScopeBadge: one cache, not three. App's boot read, this hook's fallback and the shared
// read would otherwise each issue namespace.list_mine with its own memo, so the hook
// joins the shared read.
function fetchMine(org: string): Promise<MyNamespaceEntry[] | null> {
  return sharedMine(org).catch(() => null);
}

/** Tests and the picker's join/leave flows: forget cached rows. */
export function resetNamespaceRoleCache(): void {
  invalidateShared("mine:");
}

export function useNamespaceRole(namespace: string | undefined): HeldRole | null {
  return useNamespaceRoleRead(namespace).role;
}

/** The role, whether list_mine is still being read for it (a null role while `loading` is
 *  not known yet, rather than known to be missing), and the rows it was read from: null
 *  while unread or when the read failed. A caller that says why a role is null reads them
 *  (`views/assistant/cards/cardStore.ts::useCardGate`). */
export interface NamespaceRoleRead {
  role: HeldRole | null;
  loading: boolean;
  rows: MyNamespaceEntry[] | null;
}

export function useNamespaceRoleRead(namespace: string | undefined): NamespaceRoleRead {
  const whoami = useStore((s) => s.whoami);
  const org = useStore((s) => s.identity?.org);
  const stored = useStore((s) => s.myNamespaces);
  // The rows list_mine answered for `org`; null rows when the read failed.
  const [fetched, setFetched] = useState<{ org: string; rows: MyNamespaceEntry[] | null } | null>(null);
  // list_mine is skipped only where the store holds the rows, or the claim settles the role
  // without them: an admin claim that reaches this namespace (`adminOn`, which reaches no
  // collection), with auth off or on a token that names no namespace, whose row could
  // answer no role.
  const settled =
    adminOn(whoami, namespace ?? "") && !(whoami?.authenticated && whoami.namespaces?.some((n) => n !== "*"));
  const needsFetch = !!whoami && !settled && stored === null;
  useEffect(() => {
    if (!org || !needsFetch) return;
    let cancelled = false;
    fetchMine(org).then((rows) => {
      if (!cancelled) setFetched({ org, rows });
    });
    return () => {
      cancelled = true;
    };
  }, [org, needsFetch, namespace]);
  const answered = fetched !== null && fetched.org === org;
  const rows = stored ?? (answered ? fetched.rows : null);
  return {
    role: roleOnNamespace(whoami, rows, namespace ?? ""),
    loading: needsFetch && !!org && !answered,
    rows,
  };
}
