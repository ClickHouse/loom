import { storedToken } from "../api";
import type { ConnectionKind } from "../api/connections";
import { claimsFromToken } from "./boot";

/** Each provider a person connects their own account to, by name. */
export const PROVIDER_LABELS: Record<ConnectionKind, string> = {
  gdrive: "Google Drive",
  notion: "Notion",
  linear: "Linear",
};

/** Whether the page's stored token names no sign-in session (no `sid` claim): a minted
 *  token, one opened from a link, or a password sign-in's token issued without a session.
 *  The server refuses the person's own connections to every such token (403
 *  `AUTH_INSUFFICIENT`, reason `sign_in_session_required`), so a page says so and sends
 *  none. Behind a proxy no token is stored, and a token that does not decode or storage
 *  that cannot be read says nothing: the server decides. */
export function lacksSignInSession(): boolean {
  try {
    const claims = claimsFromToken(storedToken());
    return claims !== null && claims.session === null;
  } catch {
    return false;
  }
}
