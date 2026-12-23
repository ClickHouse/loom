import { post, type RequestOpts } from "../api";

/** One consent a person gave a bot to read as them, cut to the caller's view. */
export interface DelegationRow {
  consent_id: string;
  bot: string;
  person: string;
  /** `admin_group`: an org admin's group consent that holds the person, in their own list
   *  only; absent from a server a release behind, which lists the person's own. */
  kind?: "person" | "admin_group";
  group?: string;
  /** On a group row: the person opted out of the bot reading as them through any group. */
  opted_out?: boolean;
  namespaces: string[];
  /** The audiences each token of the consent is bound to one of; empty binds none. Absent
   *  from a server a release behind, whose consents name no audience. */
  audiences?: string[];
  /** Each of `audiences` in the consent page's words: a group by its display name, never its
   *  id. Absent from a server a release behind. */
  audience_names?: string[];
  granted_at: string;
  expires_at: string;
  /** The last token issued under it within 30 days; null for none, or not read. */
  last_used_at: string | null;
  /** Within the renewal notice: the bot asks the person again before it ends. */
  renewable: boolean;
}

export interface DelegationPage {
  org: string;
  scope: "own" | "org";
  delegations: DelegationRow[];
  /** Passed back as `cursor` for the next page; "" on the last one. */
  next_cursor: string;
  /** The last uses could not be read: no row's `last_used_at` says anything. */
  last_use_unread: boolean;
}

export function listDelegations(
  {
    org,
    scope,
    bot,
    person,
    cursor,
  }: { org: string; scope: "own" | "org"; bot?: string; person?: string; cursor?: string },
  opts: RequestOpts = {},
): Promise<DelegationPage> {
  return post(
    "/v1/delegation.list",
    { org, scope, ...(bot ? { bot } : {}), ...(person ? { person } : {}), ...(cursor ? { cursor } : {}) },
    opts.signal,
  );
}

export function revokeDelegation(
  { org, consentId }: { org: string; consentId: string },
  opts: RequestOpts = {},
): Promise<{ consent_id: string; revoked: boolean; effective_within_s: number; opted_out?: boolean }> {
  return post("/v1/delegation.revoke", { org, consent_id: consentId }, opts.signal);
}

/** An org admin's consent for a bot to read as any member of one group, cut to the
 *  caller's view. */
export interface GroupConsent {
  consent_id: string;
  bot: string;
  group: string;
  namespaces: string[];
  granted_by: string;
  granted_at: string;
  expires_at: string;
}

export interface GroupConsentPage {
  org: string;
  consents: GroupConsent[];
  next_cursor: string;
  /** The longest a group consent may last from now, in days. */
  max_days: number;
}

export function listGroupConsents(
  { org, bot, cursor }: { org: string; bot?: string; cursor?: string },
  opts: RequestOpts = {},
): Promise<GroupConsentPage> {
  return post(
    "/v1/delegation.admin_consent.list",
    { org, ...(bot ? { bot } : {}), ...(cursor ? { cursor } : {}) },
    opts.signal,
  );
}

export function setGroupConsent(
  { org, bot, group, expiresAt }: { org: string; bot: string; group: string; expiresAt: string },
  opts: RequestOpts = {},
): Promise<{ consent: GroupConsent; created: boolean }> {
  return post("/v1/delegation.admin_consent.set", { org, bot, group, expires_at: expiresAt }, opts.signal);
}

export function revokeGroupConsent(
  { org, bot, group }: { org: string; bot: string; group: string },
  opts: RequestOpts = {},
): Promise<{ bot: string; group: string; revoked: boolean; effective_within_s: number }> {
  return post("/v1/delegation.admin_consent.revoke", { org, bot, group }, opts.signal);
}
