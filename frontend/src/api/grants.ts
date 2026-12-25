// A namespace's grant writes behind the `api.ts` barrel: the members dialog and a
// repository's Access tab call them. The grant reads the shell makes stay in `api.ts`.
import { post } from "../api";
import type { GrantRole, Identity } from "../api";

export async function createGrant(
  id: Pick<Identity, "org" | "namespace">,
  subject: string,
  role: GrantRole,
  /** The server refuses a create below the subject's current role (409
   *  GRANT_WOULD_DOWNGRADE) unless `replace` is set. Only the explicit "change role"
   *  control passes it; "add member" never does, so re-adding an existing admin as writer
   *  cannot demote them. `fieldClasses` sets the field classes the grant lets its subject
   *  read unmasked; left out, the grant keeps those it lists. `expiresAt` (an ISO time)
   *  ends the grant then, and `reason` says why it was given; over a live grant a create
   *  without them keeps the grant's, and with `replace` writes them as sent. */
  opts: { replace?: boolean; fieldClasses?: string[]; expiresAt?: string | null; reason?: string } = {},
): Promise<unknown> {
  return post("/v1/grants.create", {
    org: id.org,
    namespace: id.namespace,
    subject,
    role,
    granted_by: "dashboard",
    ...(opts.replace ? { replace: true } : {}),
    ...(opts.fieldClasses ? { field_classes: opts.fieldClasses } : {}),
    ...(opts.expiresAt ? { expires_at: opts.expiresAt } : {}),
    ...(opts.reason ? { reason: opts.reason } : {}),
  });
}

/** A place whose rows were written from the namespace a revoke narrows: once the grant
 *  goes, only people who can still read that namespace are served them. `rows` is estimated
 *  as of each entry's last count, so it can trail writes made since; `counted` is false
 *  while one of the place's entries has not been counted yet, and `rows` is then a lower
 *  bound. */
export type WithheldTarget = { namespace: string; rows: number; counted?: boolean };

export type RevokeReply = {
  revoked: boolean;
  /** A dry run's answer: nothing was revoked. */
  dry_run?: boolean;
  /** A dry run of a revoke of `everyone` or `public`: each place the caller reads whose
   *  rows the revoke would withhold. */
  withheld?: WithheldTarget[];
  /** `withheld` was cut at its first 200 places. */
  withheld_truncated?: boolean;
};

export async function revokeGrant(
  id: Pick<Identity, "org" | "namespace">,
  subject: string,
  /** `dryRun`: change nothing, and report the rows the revoke would withhold. */
  opts: { dryRun?: boolean } = {},
): Promise<RevokeReply> {
  return post<RevokeReply>("/v1/grants.revoke", {
    org: id.org,
    namespace: id.namespace,
    subject,
    ...(opts.dryRun ? { dry_run: true } : {}),
  });
}

export async function approveGrant(
  id: Pick<Identity, "org" | "namespace">,
  subject: string,
  decision: "approve" | "reject" = "approve",
  /** Approve with a different role than was asked for (a maintainer request answered as reader). Omit = as asked. */
  role?: GrantRole,
): Promise<{ decision: string; role: GrantRole | null }> {
  const body: Record<string, unknown> = { org: id.org, namespace: id.namespace, subject, decision };
  if (role) body.role = role;
  return post("/v1/grants.approve", body);
}
