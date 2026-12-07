// An invitation link (`/spaces#invite=<secret>&org=…&namespace=…`), taken out of the address
// into this tab's session by Namespaces in your org, which offers to accept it. A password
// sign-in reloads the page, fragment and all; single sign-on makes no link.

/** The session key for an invitation link's `{ secret, org, namespace }`. */
export const INVITE_LINK = "loom_invite_v1";

export interface InviteLink {
  secret: string;
  org: string;
  namespace: string;
}

// Where session storage refuses the link, the page holds it until it reloads.
let held: InviteLink | null = null;

/** Take an invitation link out of the address into this tab's session, and return it. */
export function takeInviteLink(): InviteLink | null {
  const { hash, pathname, search } = window.location;
  if (!hash.startsWith("#invite=")) return null;
  history.replaceState(history.state, "", pathname + search);
  const p = new URLSearchParams(hash.slice(1));
  const [secret, org, namespace] = [p.get("invite"), p.get("org"), p.get("namespace")];
  if (!secret || !org || !namespace) return null;
  const link = { secret, org, namespace };
  try {
    sessionStorage.setItem(INVITE_LINK, JSON.stringify(link));
    held = null;
  } catch {
    held = link;
  }
  return link;
}

/** The link this tab keeps for a later visit, if any. */
export function keptInviteLink(): InviteLink | null {
  if (held) return held;
  try {
    const v = JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null") as Partial<InviteLink> | null;
    if (v && typeof v.secret === "string" && typeof v.org === "string" && typeof v.namespace === "string") {
      return { secret: v.secret, org: v.org, namespace: v.namespace };
    }
  } catch {
    /* unreadable or no session storage */
  }
  return null;
}

/** Forget `secret`'s link, and not one opened since; with a held link, also the older one
 *  storage kept, which it replaced. */
export function dropInviteLink(secret: string): void {
  if (keptInviteLink()?.secret !== secret) return;
  held = null;
  try {
    sessionStorage.removeItem(INVITE_LINK);
  } catch {
    /* no session storage: nothing was kept */
  }
}

/** At sign-out of `org`, forget a link kept for it (or for any org, when the org is not
 *  known): the link admits whoever opens it, and the next account signed in on this tab is
 *  not the person it was sent to. A link to another org stays for the sign-in there it asks
 *  for. */
export function dropInviteLinkAtSignOut(org: string | undefined): void {
  const kept = keptInviteLink();
  if (kept && (!org || kept.org === org)) dropInviteLink(kept.secret);
}
