import { storedToken } from "../api";
import type { ConnectionKind } from "../api/connections";
import { claimsFromToken } from "./boot";

/** Each provider a person connects their own account to, by name. */
export const PROVIDER_LABELS: Record<ConnectionKind, string> = {
  gdrive: "Google Drive",
  notion: "Notion",
  linear: "Linear",
};

/** Whether the stored token has no `sid`, which the server refuses with `sign_in_session_required`.
 *  A missing or unreadable token leaves the decision to the server. */
export function lacksSignInSession(): boolean {
  try {
    const claims = claimsFromToken(storedToken());
    return claims !== null && claims.session === null;
  } catch {
    return false;
  }
}
