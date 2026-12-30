// A rolling upgrade can have tabs that still use the two separate keys.
export const KEY_SESSION = "loom_session_v1";
export const KEY_TOKEN = "loom_token_v1";
export const KEY_REFRESH = "loom_refresh_v1";
// The OAuth client the dashboard's session refreshes and signs out as.
export const DASHBOARD_CLIENT = "loom-dashboard";

// Set by a sign-out in this browser and cleared by the next sign-in: until then, a tab that
// loses the token or reloads goes to a plain sign-in, not "your session ended", whose SSO
// gate would sign the person back in.
export const KEY_SIGNED_OUT = "loom_signed_out_v1";

/** Whether the person signed out in this browser (in any tab) and has not signed in since. */
export function signedOut(): boolean {
  return localStorage.getItem(KEY_SIGNED_OUT) !== null;
}
