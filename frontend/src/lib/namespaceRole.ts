import { useEffect, useState } from "react";
import type { MineRows, MyNamespaceEntry, WhoAmI } from "../api";
import { currentMine, invalidateShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";
import { adminOn, heldRole, rolePerRow, rowRole } from "./role";
import { repoRoleWord } from "./namespace";

/**
 * The caller's role on one namespace — what the role chip next to ScopeBadge shows and
 * what gates the write CTAs.
 *
 * Sources, in order (`heldRole` in `lib/role.ts`):
 * - the gate's own answer on the namespace's row from `namespace.list_mine`: the role the
 *   server's gate gives the token there (`token_role`), or `"none"` where the gate answered
 *   that it holds no role. It wins over any claim: the gate refuses an org admin's token
 *   on a restricted namespace it names with no direct grant;
 * - auth off (`authenticated: false` for the server's single user, `authOffWhoami`):
 *   the operator is the user — admin everywhere;
 * - an ADMIN / ORG_ADMIN claim on a token the server admits past what its claim names and
 *   its grants (whoami's `reads_org`: an org admin's own reach, or a flat `*` claim), on a
 *   token that is not delegated: admin (`adminOn`), but on a namespace the token names
 *   under a claim below org admin, where the gate caps the claim at a grant its subject
 *   holds, and on a collection, which no claim reaches. A PLATFORM_ADMIN claim counts for
 *   nothing here. Any other admin claim is read from the namespace's row, as a writer
 *   claim is;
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

/** Clear the membership cache between tests. */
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

// A panel can be the first to get a role after boot failed. Keep restrictions
// for that sign-in even when the shared request expires. Never reuse its grants.
const limits = new WeakMap<WhoAmI, { org: string; names: ReadonlySet<string> }>();

function restricted(who: WhoAmI, rows: MineRows): Set<string> {
  const names = new Set(rows.denied);
  for (const name of rows.grantOnly ?? []) names.add(name);
  for (const row of rows) {
    if (rowRole(who, row, rows) === "none" || row.token_role === "viewer" || row.token_role === "writer") {
      names.add(row.namespace);
    }
  }
  return names;
}

/** Only the names of earlier restrictions can cross a change of credentials. */
export function roleLimits(org: string, who: WhoAmI, rows: MineRows | null): Set<string> {
  if (rows) return restricted(who, rows);
  const prior = limits.get(who);
  return new Set(prior?.org === org ? prior.names : []);
}

/** Only a new answer for this namespace can lift an earlier restriction.
 *  A list can be complete and still omit a formerly listed namespace. */
export function keepRoleLimits(
  org: string,
  who: WhoAmI,
  rows: MineRows,
  confirmed?: string,
  standard?: ReadonlySet<string>,
) {
  const now = useStore.getState();
  if (now.whoami !== who || now.identity?.org !== org || now.sessionExpired) return;
  const blocked = roleLimits(org, who, now.myNamespaces);
  if (now.reachRefused) blocked.add(now.reachRefused);
  const grantOnly = new Set(rows.grantOnly);
  for (const row of rows) {
    if (row.added || row.status === "pending") continue;
    const direct = row.role !== "jwt" && !rolePerRow(who) && rows.token_roles_read !== false;
    if (row.token_role) {
      blocked.delete(row.namespace);
      grantOnly.delete(row.namespace);
    } else if (
      direct &&
      (row.namespace !== now.reachRefused || confirmed === row.namespace) &&
      (blocked.delete(row.namespace) || grantOnly.has(row.namespace))
    ) {
      // Only a standard memory confirmed for this sign-in can use the wider claim.
      if (standard?.has(row.namespace)) grantOnly.delete(row.namespace);
      else grantOnly.add(row.namespace);
    }
  }
  if (blocked.size || rows.denied) rows.denied = blocked;
  if (grantOnly.size || rows.grantOnly) rows.grantOnly = grantOnly;
  limits.set(who, { org, names: restricted(who, rows) });
}

export function useNamespaceRoleRead(namespace: string | undefined): NamespaceRoleRead {
  const whoami = useStore((s) => s.whoami);
  const org = useStore((s) => s.identity?.org);
  const stored = useStore((s) => s.myNamespaces);
  const [fetched, setFetched] = useState<{
    org: string;
    whoami: WhoAmI;
    request: ReturnType<typeof sharedMine>;
    rows: MyNamespaceEntry[] | null;
  } | null>(null);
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
    const request = sharedMine(org);
    request
      .catch(() => null)
      .then((rows) => {
        if (cancelled) return;
        if (rows && currentMine(org, request) && !useStore.getState().myNamespaces) keepRoleLimits(org, whoami, rows);
        setFetched({ org, whoami, request, rows });
      });
    return () => {
      cancelled = true;
    };
  }, [org, needsFetch, namespace, whoami]);
  // A retry can reject this same answer after a namespace switch.
  const answered = fetched !== null && fetched.org === org && fetched.whoami === whoami;
  const rows = stored ?? (answered && currentMine(fetched.org, fetched.request) ? fetched.rows : null);
  const prior = whoami && !rows ? limits.get(whoami) : undefined;
  return {
    role:
      prior && prior.org === org && namespace && prior.names.has(namespace)
        ? "none"
        : roleOnNamespace(whoami, rows, namespace ?? ""),
    loading: needsFetch && !!org && !answered,
    rows,
  };
}
