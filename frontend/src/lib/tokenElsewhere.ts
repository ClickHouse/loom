// Another tab's sign-in, sign-out or refused token, heard through the storage event. It
// ships in the session card's chunk (which App fetches as it loads), not the shell's.
import { ownsToken, signedOut, storedToken, type WhoAmI } from "../api";
import { canReadNamespace } from "./namespace";
import { openedOrg } from "./openedOrg";
import { hasOwnReach, readsOrg } from "./role";
import { reloadPage } from "./navigation";
import { endSession, sessionEndedNote, whoamiWhenReady } from "./session";
import { currentMine, pauseMemberships, sharedMine } from "./sharedReads";
import { useStore } from "./state";

let recheck: { timer: ReturnType<typeof setTimeout>; run: () => Promise<void> } | undefined;

/** Retry a failed identity check before reading grants for the new sign-in. */
export const retrySignInCheck = () => recheck?.run();

/** Another tab of this origin stored a token (a sign-in there) or dropped it. Dropped by a
 *  sign-out: this tab reloads to a plain sign-in. Dropped by a refusal: this tab's session
 *  ended too. Stored: once the server confirms it is the same person, this page carries on
 *  with their identity and roles read again; anyone else gets a fresh page, so nothing the
 *  last person read stays on screen. `lost`: the token stored before, which a session that
 *  ends here takes its gate's reason from (the stored one is already gone or replaced). */
export async function tokenChangedElsewhere(token: string | null, lost: string | null): Promise<void> {
  // Run late (this chunk loads after the page): a change since then decides instead, so
  // this one never clears a token stored after it.
  if (storedToken() !== token) return;
  clearTimeout(recheck?.timer);
  recheck = undefined;
  const s = useStore.getState;
  const before = s().whoami;
  if (!before) return;
  if (token === null) {
    if (signedOut()) reloadPage();
    else if (!s().sessionExpired) endSession(lost);
    return;
  }
  // A token naming someone else is a fresh page at once: until a reload, every call here
  // would carry it under the last person's page.
  if (!before.subject || !ownsToken(token)) {
    reloadPage();
    return;
  }
  // Keep the page mounted without the previous sign-in's claims or grants.
  // The same person can now be using a token with less access.
  const checking: WhoAmI = { authenticated: true, subject: before.subject, org: before.org };
  const pending = () => s().whoami === checking;
  pauseMemberships(pending);
  s().setMyNamespaces(null);
  s().setWhoami(checking);
  let now: WhoAmI;
  try {
    now = await whoamiWhenReady();
  } catch {
    if (pending() && storedToken() === token) {
      const run = async () => {
        if (pending() && storedToken() === token) await tokenChangedElsewhere(token, lost);
      };
      recheck = { run, timer: setTimeout(() => void run(), 30_000) };
    }
    return;
  }
  // Another change landed while whoami answered: that one decides.
  if (!pending() || storedToken() !== token) return;
  // A token the server refuses is nobody's: this session ended, and the page stays. One it
  // accepts is checked against this page's person below.
  if (!now.authenticated) {
    if (!s().sessionExpired) endSession(lost);
    return;
  }
  // A platform admin may be working in another org in just this tab.
  const org = openedOrg(now) || now.org || "dev";
  const sameOrg = () => !s().identity || s().identity?.org === org;
  if (now.subject !== before.subject || (now.org ?? "") !== (before.org ?? "") || !sameOrg()) {
    reloadPage();
    return;
  }
  s().setWhoami(now);
  s().setSessionExpired(false);
  sessionEndedNote();
  const current = () => storedToken() === token && s().whoami === now && sameOrg() && !s().sessionExpired;
  try {
    const request = sharedMine(org);
    const rows = await request;
    if (current() && currentMine(org, request) && s().myNamespaces === null) s().setMyNamespaces(rows);
  } catch {
    /* The picker and the page can retry the membership read. */
  }
  // Verification removed the old token's reach. Check the open link and
  // the org list again under the replacement token.
  if (current() && readsOrg(now)) {
    const reach = await import("./ownReach").catch(() => null);
    if (!reach || !current()) return;
    const linked = s().identity?.namespace;
    await Promise.all([
      linked && !canReadNamespace(linked, now.namespaces ?? [], s().myNamespaces)
        ? reach.reachAtBoot(org, linked, null)
        : null,
      hasOwnReach(now) ? reach.reachOrg(org) : null,
    ]);
  }
}
