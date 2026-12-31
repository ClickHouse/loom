// A namespace's grant writes behind the `api.ts` barrel: the members dialog and a
// repository's Access tab call them. The grant reads the shell makes stay in `api.ts`.
import { post } from "../api";
import type { GrantRole, Identity } from "../api";

/** A place whose rows were written from a namespace a grant change narrows: once it lands,
 *  only people who can still read that namespace are served them. `rows` is estimated as of
 *  each entry's last count, so it can trail writes made since; `counted` is false while one
 *  of the place's entries has not been counted yet, and `rows` is then a lower bound.
 *  `by_rule`: `rows` by the removal rule each rested on. */
export type WithheldTarget = { namespace: string; rows: number; counted?: boolean; by_rule?: Record<string, number> };

/** A document source that writes into a collection, as a public grant's dry run names it. */
export type FeedingSource = { name: string; kind: string; sync_status: string; last_synced_at: string | null };

/** What a grant of a collection to `public` opens, as any reader of it may be told: its own
 *  documents that carry no removal entry, which every reader reads, and the sources that
 *  write into it, at most 200 (`feeding_sources_truncated` past them). */
export type PublicGrantOpened = {
  items_without_removals: number;
  feeding_sources: FeedingSource[];
  feeding_sources_truncated?: boolean;
};

/** What a public grant opens and what stays withheld from it, counted over what the caller
 *  reads: its own documents, memory rows and records, each place whose rows its lapsing
 *  removals withhold, and the rows of its derived shadow that stay withheld. */
export type PublicGrantCounts = PublicGrantOpened & {
  items_readable: number;
  rows_readable: number;
  lapsed_withheld: WithheldTarget[];
  lapsed_withheld_truncated?: boolean;
  shadow_rows_withheld: number;
};

/** A source read by every reader of its collection whose acknowledged reader count a grant
 *  exceeds: the count stored and the count with the grant. */
export interface AckRenewal {
  namespace: string;
  name: string;
  reader_count: number;
  reader_count_after: number;
}

/** What a grant's dry run would renew, and the hash its confirm sends as `preview_sha256`. */
export interface GrantRenewalPreview {
  renewals: AckRenewal[];
  renewals_truncated: boolean;
  preview_sha256: string;
}

/** The renewal fields a grant, an invitation's grant and an approval answer. */
export interface RenewalAnswer {
  /** A dry run: what the call would renew; absent from an older server. */
  renewal?: GrantRenewalPreview | null;
  /** A confirm: the sources it renewed. */
  renewed?: AckRenewal[];
  /** More sources were renewed than `renewed` lists. */
  renewed_truncated?: boolean;
}

/** The pair a grant takes when it widens an acknowledged source: `dryRun` writes nothing
 *  and answers `renewal`; `previewSha256`, its hash, renews and writes. */
export interface RenewOpts {
  dryRun?: boolean;
  previewSha256?: string;
}

/** The body fields of `RenewOpts`, each sent only when set. */
export const renewFields = (o: RenewOpts) => ({
  ...(o.dryRun && { dry_run: true }),
  ...(o.previewSha256 && { preview_sha256: o.previewSha256 }),
});

export type GrantReply = RenewalAnswer & {
  subject: string;
  role: GrantRole;
  /** False for a dry run's answer: nothing was granted. */
  granted?: boolean;
  /** A dry run of a grant to `public`: what it would open, and the hash its confirm sends. */
  preview?: (PublicGrantCounts & { preview_sha256: string }) | null;
  /** A confirmed grant to `public`: what its dry run counted as opened. */
  previewed?: PublicGrantOpened | null;
  /** A confirmed grant to `public`: the counts taken again as it was granted. */
  applied?: PublicGrantCounts | null;
  ignored_args?: string[] | null;
};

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
   *  without them keeps the grant's, and with `replace` writes them as sent. `dryRun`
   *  grants nothing and answers a grant to `public`'s preview, or for any other subject the
   *  sources it would renew (`renewal`); `previewSha256`, the dry run's hash, grants. */
  opts: {
    replace?: boolean;
    fieldClasses?: string[];
    expiresAt?: string | null;
    reason?: string;
    dryRun?: boolean;
    previewSha256?: string;
  } = {},
): Promise<GrantReply> {
  return post<GrantReply>("/v1/grants.create", {
    org: id.org,
    namespace: id.namespace,
    subject,
    role,
    granted_by: "dashboard",
    ...(opts.replace ? { replace: true } : {}),
    ...(opts.fieldClasses ? { field_classes: opts.fieldClasses } : {}),
    ...(opts.expiresAt ? { expires_at: opts.expiresAt } : {}),
    ...(opts.reason ? { reason: opts.reason } : {}),
    ...renewFields(opts),
  });
}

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
  /** An approval that widens an acknowledged source takes the pair (`RenewOpts`). */
  opts: RenewOpts = {},
): Promise<RenewalAnswer & { decision: string; role: GrantRole | null }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    subject,
    decision,
    ...renewFields(opts),
  };
  if (role) body.role = role;
  return post("/v1/grants.approve", body);
}
