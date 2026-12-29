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
 *  (404, LOOM_SELF_SIGNUP=off). */
export async function selfSignup(
  namespace: string,
  opts: { org?: string; email?: string; password?: string } = {},
): Promise<SelfSignupResponse | null> {
  const body: Record<string, unknown> = { namespace };
  if (opts.org) body["org"] = opts.org;
  if (opts.email) body["email"] = opts.email;
  if (opts.password) body["password"] = opts.password;
  const r = await fetch("/v1/auth/self-signup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: boundedSignal(),
  });
  if (r.status === 404) return null; // self-signup disabled
  if (!r.ok) throw await apiErrorFromResponse(r);
  return readJson(r);
}
