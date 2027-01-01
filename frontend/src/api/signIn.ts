// The sign-in gate's two calls: password sign-in and self-signup. Apart from api.ts, which
// re-exports them: only the gate, which loads on demand, makes them, so the entry chunk does
// not carry them.
import { boundedSignal, readJson } from "../api";
import { apiErrorFromResponse } from "../lib/errors";

// Self-signup: the new account's sign-in session, as a password sign-in's.
export interface SelfSignupResponse {
  token: string;
  /** Absent from an older server while an upgrade rolls, whose token has no session. */
  refresh_token?: string;
  namespace: string;
  // Personal namespace + the explicit one — what the user now owns.
  namespaces: string[];
  org: string;
  subject: string;
  expires_at: string | null;
  // With an invitation link: whether the server saw the account hold at least the
  // invitation's role. False: the account was made but is not known to hold it; keep the
  // link and accept it signed in, and the server answers the role or that the link admits
  // nobody now.
  invite_accepted: boolean;
}

// Password sign-in: email-or-namespace + password → a sign-in session: its access token, and
// the refresh token that replaces it (`setSession`).
export interface LoginResponse {
  token: string;
  /** Absent from an older server while an upgrade rolls, whose token has no session. */
  refresh_token?: string;
  subject: string;
  org: string;
  namespaces: string[];
  expires_at: string | null;
}

/** `org`: the org whose account signs in; empty for the org host's, else the default org. */
export async function loginWithPassword(identifier: string, password: string, org = ""): Promise<LoginResponse> {
  const r = await fetch("/v1/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(org ? { identifier, password, org } : { identifier, password }),
    signal: boundedSignal(),
  });
  if (!r.ok) throw await apiErrorFromResponse(r);
  return readJson(r);
}

/** Claim a chosen namespace as a password account, signed in. Null when self-signup is off
 *  (404, LOOM_SELF_SIGNUP=off). With `invite`, an invitation link's parts, the account is
 *  made in the link's org with the invitation's email and accepts it; a link that admits
 *  nobody is an error, not null. */
export async function selfSignup(
  namespace: string,
  opts: {
    org?: string;
    email?: string;
    password?: string;
    invite?: { secret: string; org: string; namespace: string };
  } = {},
): Promise<SelfSignupResponse | null> {
  const body: Record<string, unknown> = { namespace };
  if (opts.org) body["org"] = opts.org;
  if (opts.email) body["email"] = opts.email;
  if (opts.password) body["password"] = opts.password;
  if (opts.invite) {
    body["org"] = opts.invite.org;
    body["invite"] = opts.invite.secret;
    body["invite_namespace"] = opts.invite.namespace;
  }
  const r = await fetch("/v1/auth/self-signup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: boundedSignal(),
  });
  if (r.status === 404 && !opts.invite) return null; // self-signup disabled
  if (!r.ok) throw await apiErrorFromResponse(r);
  return readJson(r);
}
