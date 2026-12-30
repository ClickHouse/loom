// Inviting a person to a namespace: a login handle that owns an active namespace or holds a
// live grant, or a verified email, is granted at once; any other email gets a single-use
// link, or a grant as typed where sign-in is single sign-on only. Where the server sends
// mail, it emails a link that admits a sign-up (`signs_up`) to the invited address, any
// other only to an address an account of the org signs in with, and a notice to a person
// granted by a verified email. With auth off, any other person is granted as typed.
// Wire shapes mirror server/identity/api/models_grants.py.
import { post } from "../api";
import type { GrantRole, Identity } from "../api";
import { type RenewalAnswer, type RenewOpts, renewFields } from "./grants";

type Scope = Pick<Identity, "org" | "namespace">;

export interface InviteResult extends RenewalAnswer {
  outcome: "granted" | "invited";
  role: GrantRole;
  /** The subject granted, for `granted`. */
  subject: string;
  invite_id: string;
  /** `/spaces#invite=<secret>&org=…&namespace=…`, for `invited`: the link without the server's address. */
  link_path: string;
  /** The whole link, when the server knows its public address. */
  url: string;
  /** When the link stops working, for `invited`; when the grant ends, for `granted`. */
  expires_at: string | null;
  emailed: boolean;
  /** For `invited`: someone with no account can sign up through the link; otherwise only an
   *  account accepts it. */
  signs_up: boolean;
}

export interface OpenInvite {
  invite_id: string;
  email: string;
  role: GrantRole;
  created_by: string;
  created_at: string;
  expires_at: string;
  // Its maker does not stand behind it now, so it admits nobody: their grants no longer make
  // them admin here, their account is disabled, or their subject or tokens as old as the
  // link are revoked. It stays listed until it is cancelled or expires.
  stopped: boolean;
}

/** `expiresAt` (an ISO time) ends a grant made at once, and `reason` says why it is given;
 *  the server refuses either where the answer would be a link, which carries neither. */
export function invite(
  id: Scope,
  to: string,
  role: GrantRole,
  /** A grant made at once that widens an acknowledged source takes the pair (`RenewOpts`). */
  opts: { expiresAt?: string | null; reason?: string } & RenewOpts = {},
): Promise<InviteResult> {
  return post("/v1/grants.invite", {
    org: id.org,
    namespace: id.namespace,
    to,
    role,
    ...(opts.expiresAt ? { expires_at: opts.expiresAt } : {}),
    ...(opts.reason ? { reason: opts.reason } : {}),
    ...renewFields(opts),
  });
}

/** How many open invitations the server reads, newest first. */
export const INVITES_READ = 200;

export function listInvites(id: Scope): Promise<{ rows: OpenInvite[]; truncated: boolean }> {
  return post("/v1/grants.list_invites", { org: id.org, namespace: id.namespace });
}

export function cancelInvite(id: Scope, inviteId: string): Promise<{ cancelled: boolean }> {
  return post("/v1/grants.cancel_invite", { org: id.org, namespace: id.namespace, invite_id: inviteId });
}

export function acceptInvite(id: Scope, secret: string): Promise<{ namespace: string; role: GrantRole; kind: string }> {
  return post("/v1/grants.accept_invite", { org: id.org, namespace: id.namespace, secret });
}

/** The link to hand over: the server's own address when it knows it, else this page's. */
export function inviteLink(r: Pick<InviteResult, "url" | "link_path">): string {
  return r.url || `${window.location.origin}${r.link_path}`;
}

/** A person's spelling, which `grants.invite` takes; a service account, a grant principal or
 *  everyone goes to `grants.create`, as the server's `has_aliases` and `is_reserved_subject` say. */
export function isPersonSpelling(subject: string): boolean {
  const lowered = subject.toLowerCase();
  const last = lowered.split("/").pop() ?? "";
  // has_aliases reads the whole spelling, is_reserved_subject the part after the last `/`.
  const aliased = !["", "*", "everyone"].includes(lowered) && !/^(sa|user|group|agent):/.test(lowered);
  return aliased && last !== "everyone" && !/^(user|group|agent):/.test(last);
}
