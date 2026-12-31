/**
 * The org directory (`org.*`, a platform admin's, on a server with auth on): the
 * deployment's orgs, each created, changed at its row's version (its display name edited, a
 * new owner claim, a suspension or a reactivation) and deleted, with a router or without
 * one (docs/architecture/cells.md, "The org directory"); and each org's
 * limits beside its usage (`/v1/admin/tenant_quota.*`, docs/architecture/org-quotas.md).
 */
import { post } from "../api";
import { ApiError } from "../lib/errors";

export type OrgState = "active" | "suspended" | "deleting" | "deleted";
export type OrgOrigin = "admin" | "self_service" | "backfill" | "config";

/** One org's directory row (`server/identity/api/models_org.py`). */
export interface Org {
  name: string;
  /** An `OrgState`, or a state a later build writes. */
  state: string;
  display_name: string;
  legacy_name: boolean;
  origin: string;
  /** Empty with no router. */
  cell: string;
  version: number;
  created_at: string;
  updated_at: string;
  owner_claim_version: number;
  /** When the last owner claim issued expires: the time stays once it has passed. Null
   *  once that claim is redeemed, for a deleted org, and when none was issued. */
  owner_claim_expires_at: string | null;
  claimed_at: string | null;
  suspended_at?: string | null;
  deleting_at?: string | null;
  deleted_at?: string | null;
  /** When a scheduled deletion starts: set by org.delete, cleared by a reactivation. */
  delete_after?: string | null;
  delete_requested_by?: string;
  delete_reason?: string;
}

/** What org.get answers: the row with its deletion's schedule, progress and receipt. */
export interface OrgWithDeletion extends Org {
  deletion: OrgDeletion | null;
}

/** A deletion's schedule, then its progress, then its receipt. */
export interface OrgDeletion {
  org: string;
  state: string;
  delete_after: string | null;
  deleting_at: string | null;
  deleted_at: string | null;
  /** The job's step, once the deletion started on the org's own cell. */
  step: string | null;
  /** When the wait for the org's in-flight work ends. */
  wait_ends_at: string | null;
  /** On a cell: when the org's content stopped opening, and when its shards' last backup
   *  expires. */
  unreadable_at: string | null;
  backups_expire_at: string | null;
  /** Once the count found nothing left: each store it counted, each 0. */
  counts: Record<string, number> | null;
  final_sums: Record<string, Record<string, number>> | null;
  verified_at: string | null;
}

/** What org.delete answers: the row and the receipt that reads its deletion. */
export interface OrgDeleted extends Org {
  /** Answered by the call that schedules or starts the deletion and by a reissue; empty
   *  for a resend and for a start of a scheduled deletion, which keep the earlier one. */
  receipt: string;
  receipt_url: string;
  emailed: boolean;
  /** Null where the org's rows are on another cell. */
  legal_holds: { namespace: string; hold_id: string }[] | null;
}

/** A row with the one-time owner claim a create or a reissue answered. */
export interface OrgClaimed extends Org {
  owner_claim: string;
  claim_url: string;
  /** Whether the mail server took the claim's mail to the `owner_email` the call named. */
  emailed: boolean;
}

export interface OrgPage {
  orgs: Org[];
  next_cursor: string;
  /** With no router: orgs in use with no directory row, on the first page with no filter. */
  unregistered?: string[];
}

export interface OrgFilters {
  state?: OrgState;
  origin?: OrgOrigin;
}

/** One change an update makes, at the row's version. */
export type OrgChange = { display_name: string } | { state: "active" | "suspended" } | { reissue_owner_claim: true };

export function listOrgs(filters: OrgFilters, cursor = "", signal?: AbortSignal): Promise<OrgPage> {
  return post<OrgPage>("/v1/org.list", { ...filters, cursor }, signal);
}

export function getOrg(name: string): Promise<OrgWithDeletion> {
  return post<OrgWithDeletion>("/v1/org.get", { name });
}

/** With `ownerEmail` the server mails the claim there and answers none. */
export function createOrg(name: string, displayName: string, ownerEmail = ""): Promise<OrgClaimed> {
  const owner = ownerEmail ? { owner_email: ownerEmail } : {};
  return post<OrgClaimed>("/v1/org.create", { name, display_name: displayName, ...owner });
}

export function updateOrg(org: Org, change: OrgChange): Promise<OrgClaimed> {
  return post<OrgClaimed>("/v1/org.update", { name: org.name, version: org.version, ...change });
}

/** A row changed since it was read: org.update, and org.delete given the version it read,
 *  answer 409 PRECONDITION_FAILED with reason "version". Their other reason, "state", is
 *  org.update's refusal of a deleting or deleted org, or org.delete's reissue of a receipt
 *  for an org with no deletion, which the server's words say. */
export function staleVersion(e: unknown): boolean {
  return e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "version";
}

/** Suspend the org and schedule its deletion after the deployment's grace; `immediate`, a
 *  platform admin's alone, starts it now and needs a reason. With the `version` of the row
 *  the page shows, an org changed since is refused rather than deleted. */
export function deleteOrg(name: string, immediate: boolean, reason: string, version?: number): Promise<OrgDeleted> {
  return post<OrgDeleted>("/v1/org.delete", { name, immediate, reason, ...(version === undefined ? {} : { version }) });
}

/** A new receipt for an org whose deletion is scheduled, under way or ended, in place of
 *  the earlier one, which stops working. */
export function reissueReceipt(name: string): Promise<OrgDeleted> {
  return post<OrgDeleted>("/v1/org.delete", { name, reissue_receipt: true });
}

export type QuotaUnit = "memories" | "documents" | "code_repos";

/** One unit's limit beside what the org holds (`server/insights/app/admin_models.py`). */
export interface QuotaStanding {
  unit: QuotaUnit;
  /** The org's own limit; null while the default applies. */
  own: number | null;
  default: number;
  /** The limit in force: 0 is no limit on memories or documents, and no repository index
   *  for code_repos. */
  limit: number;
  /** Null while the org is not counted, or when its count was not read. */
  usage: number | null;
  /** The count could not be read: a null usage is unknown, not uncounted. */
  usage_unread: boolean;
  ratio: number | null;
  /** False for memories and documents on a ClickHouse-only deployment, which holds no org
   *  to them. */
  enforced: boolean;
}

export interface QuotaList {
  /** The orgs named that the caller may read, each with its three units. */
  orgs: { org: string; units: QuotaStanding[] }[];
  authority: "postgres" | "clickhouse";
  /** The share of a limit at which an org is near it. */
  near_ratio: number;
}

/** The limits and usage of at most 200 orgs, one page of `org.list`. */
export function listQuotas(orgs: string[], signal?: AbortSignal): Promise<QuotaList> {
  return post<QuotaList>("/v1/admin/tenant_quota.list", { orgs }, signal);
}

/** Set the org's own limit in `unit`, or with null clear it so the default applies. */
export function setQuota(org: string, unit: QuotaUnit, limit: number | null): Promise<unknown> {
  return post("/v1/admin/tenant_quota.set", limit === null ? { org, unit, clear: true } : { org, unit, limit });
}

/** The row alone: the page keeps no owner claim. */
export function withoutClaim(org: Org | OrgClaimed): Org {
  const { owner_claim: _claim, claim_url: _url, ...row } = org as OrgClaimed;
  return row;
}

/** The server's name rule for a new org (`OrgCreateInput.name`): a DNS label of 1 to 63
 *  of a-z, 0-9 and '-', starting and ending with a letter or digit, not starting with
 *  'xn--'. */
export function orgNameRefusal(name: string): string | null {
  if (!/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(name)) {
    return "Use 1 to 63 lowercase letters, digits and hyphens, starting and ending with a letter or digit.";
  }
  if (name.startsWith("xn--")) return "A name can't start with xn--.";
  return null;
}
