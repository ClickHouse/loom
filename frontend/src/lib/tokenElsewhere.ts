// Another tab's sign-in, sign-out or refused token, heard through the storage event. It
// ships in the session card's chunk (which App fetches as it loads), not the shell's.
import { type MineRows, type MyNamespaceEntry, ownsToken, signedOut, storedToken, type WhoAmI } from "../api";
import { openedOrg } from "./openedOrg";
import { isReferenceKind, referenceKinds } from "./namespace";
import { keepRoleLimits, roleLimits } from "./namespaceRole";
import { checkingRoles, readsEveryNamespaceOf, readsOrgOf } from "./role";
import { reloadPage } from "./navigation";
import { endSession, sessionEndedNote, whoamiWhenReady } from "./session";
import { currentMine, pauseMemberships, sharedMine } from "./sharedReads";
import { pageNamespace, useStore } from "./state";

// A second renewal can interrupt the first before the grants arrive.
const checkingLimits = new WeakMap<WhoAmI, ReadonlySet<string>>();
let recheck: { timer: ReturnType<typeof setTimeout>; run: () => Promise<void> } | undefined;

/** Retry a failed identity check before reading grants for the new sign-in. */
export const retrySignInCheck = () => recheck?.run();

/** Another tab of this origin stored a token (a sign-in there) or dropped it. Dropped by a
 *  sign-out: this tab reloads to a plain sign-in. Dropped by a refusal: this tab's session
 *  ended too. Stored: once the server confirms it is the same person, this page carries on
 *  with their identity and roles read again; anyone else gets a fresh page, so nothing the
 *  last person read stays on screen. `lost`: the token stored before, which a session that
 *  ends here takes its gate's reason from (the stored one is already gone or replaced). */
export function tokenChangedElsewhere(token: string | null, lost: string | null): Promise<void> {
  return checkSignIn(token, lost, 0);
}

async function checkSignIn(token: string | null, lost: string | null, changes: number): Promise<void> {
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
  const checking: WhoAmI = { authenticated: true, subject: before.subject, org: before.org, ns_roles: checkingRoles };
  const refused = s().reachRefused;
  const earlier = checkingLimits.get(before);
  const limited = earlier
    ? new Set(earlier)
    : roleLimits(s().identity?.org ?? before.org ?? "dev", before, s().myNamespaces);
  if (refused) limited.add(refused);
  checkingLimits.set(checking, limited);
  const pending = () => s().whoami === checking;
  pauseMemberships(pending);
  // A second sign-in can arrive before the first list has loaded.
  const previous: MineRows | null = s().myNamespaces;
  if (previous && !previous.listUnread) {
    referenceKinds.clear();
    for (const row of previous) if (isReferenceKind(row.kind)) referenceKinds.set(row.namespace, row.kind);
  }
  s().setMyNamespaces(null);
  s().setWhoami(checking);
  const run = async () => {
    const latest = storedToken();
    if (pending() && latest) await tokenChangedElsewhere(latest, latest === token ? lost : token);
  };
  const retryLater = () => {
    recheck = { run, timer: setTimeout(() => void run(), 30_000) };
  };
  // A password refresh can replace the token in this tab without a storage event.
  const restart = () => {
    const latest = storedToken();
    if (latest) return checkSignIn(latest, latest === token ? lost : token, changes + 1);
  };
  // A series of short-lived tokens must not start an endless stream of requests.
  if (changes > 1) return retryLater();
  const now = await whoamiWhenReady().catch(() => null);
  if (!pending()) return;
  if (storedToken() !== token) return restart();
  if (!now) return retryLater();
  if (!now.authenticated) {
    if (!s().sessionExpired) endSession(lost);
    return;
  }
  const org = openedOrg(now) || now.org || "dev";
  const sameOrg = () => !s().identity || s().identity?.org === org;
  // A boot still choosing its landing page cannot resume under the old claims.
  if (!s().identity || now.subject !== before.subject || (now.org ?? "") !== (before.org ?? "") || !sameOrg()) {
    reloadPage();
    return;
  }
  // Even a named claim may have no access to a restricted namespace.
  // A refused URL can name a different namespace than the saved landing page.
  const linked = pageNamespace();
  let reached: MyNamespaceEntry | null = null;
  let denied = false;
  let standard: "claim" | "grant" | undefined;
  // The reach is the token's own org's: never in an org a platform admin opened.
  const reaches = readsOrgOf(now, org);
  if (linked && reaches) {
    try {
      const reach = await import("./ownReach");
      if (!pending()) return;
      if (storedToken() !== token) return restart();
      reached = await reach.reachRow(org, linked);
      if (reached) standard = reach.standardMemoryAccess(org, now, reached);
    } catch {
      if (!pending()) return;
      return storedToken() === token ? retryLater() : restart();
    }
    if (!pending()) return;
    if (storedToken() !== token || !sameOrg() || pageNamespace() !== linked) return restart();
    if (!reached) {
      // Reloading could reopen the refused link on a claim or saved pick.
      // Keep the original address, but leave no selected namespace behind it.
      s().bootIdentity({ org, namespace: "", agent: "loom-ui" }, linked);
      limited.add(linked);
      denied = true;
    }
  }
  // A successful read of a restricted namespace confirms access, not an
  // org-wide admin role. Keep actions unavailable until its own grant arrives.
  if (reached?.restricted) limited.add(linked);
  else if (standard === "claim") limited.delete(linked);
  if (limited.size) {
    s().setMyNamespaces(
      Object.assign([], {
        denied: limited,
        listUnread: !denied,
        token_roles_read: false,
        reachUnread: reached?.restricted ? linked : undefined,
      }),
    );
  }
  s().setWhoami(now);
  if (denied) s().setReachRefused(linked);
  if (
    reached &&
    !reached.restricted &&
    (s().deniedNamespace === linked || !now.namespaces?.includes(reached.namespace))
  )
    s().addReachedNamespace(reached);
  const pendingRows = s().myNamespaces;
  s().setSessionExpired(false);
  sessionEndedNote();
  const current = () => s().whoami === now && sameOrg() && !s().sessionExpired;
  if (!denied) {
    try {
      if (limited.has(linked) && !reaches) {
        // A named token can hold a higher direct grant on standard memory.
        const { recoverMemberships } = await import("./recoverMemberships");
        if (current() && storedToken() === token && s().myNamespaces === pendingRows) await recoverMemberships(org);
      } else {
        const request = sharedMine(org);
        const rows = await request;
        if (current() && currentMine(org, request) && s().myNamespaces === pendingRows) {
          keepRoleLimits(org, now, rows, undefined, standard === "grant" ? new Set([linked]) : undefined);
          s().setMyNamespaces(rows);
        }
      }
    } catch {
      /* The picker and the page can retry the membership read. */
    }
  }
  if (!current()) return;
  if (storedToken() !== token) return restart();
  if (readsEveryNamespaceOf(now, org)) {
    const reach = await import("./ownReach").catch(() => null);
    if (!reach || !current()) return;
    if (storedToken() !== token) return restart();
    await reach.reachOrg(org);
    if (current() && storedToken() !== token) return restart();
  }
}
