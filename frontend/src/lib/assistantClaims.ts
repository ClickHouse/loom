// The reason a token's own claims keep the assistant from answering, in its own module so
// the header can read it before the assistant's code loads (the boot chunk's budget).
import { readScopeFromClaims } from "./readScope";
import { membershipToken } from "./sharedReads";
import type { AssistantReason } from "./assistantLayout";
import { tokenPayload } from "./boot";

/** The reason the token's own claims give, read without verification (the route's refusal
 *  stays the truth): an org-wide token, a read scope narrower than the namespace.
 *  A token that expires soon is the route's to say (a first-party session is refreshed). */
export function claimReason(): AssistantReason | null {
  const token = membershipToken();
  if (token === undefined) return { kind: "token_state" };
  const c = tokenPayload(token);
  if (!c) return null;
  if (c.org === "*") return { kind: "org_wide" };
  const { readScope, readUserId } = readScopeFromClaims(c);
  if (!readScope) return null;
  return {
    kind: "narrowed",
    scope: readScope === "own_session" ? "one session" : readUserId ? `user ${readUserId}` : "one user",
  };
}
