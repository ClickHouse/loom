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

// The card prints the link's namespace and org before the server has read it, so a link
// is kept only when they read as names, not sentences: no whitespace, and a namespace of
// at most the 128 characters the server takes. The server registers names the create
// dialog refuses (`team_alpha`), so no stricter pattern applies.
const named = (org: string, namespace: string) => /^\S+$/.test(org) && /^\S{1,128}$/.test(namespace);

/** Take an invitation link out of the address into this tab's session, and return it. */
export function takeInviteLink(): InviteLink | null {
  const { hash, pathname, search } = window.location;
  if (!hash.startsWith("#invite=")) return null;
  history.replaceState(history.state, "", pathname + search);
  const p = new URLSearchParams(hash.slice(1));
  const [secret, org, namespace] = [p.get("invite"), p.get("org"), p.get("namespace")];
  if (!secret || !org || !namespace || !named(org, namespace)) return null;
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
    if (
      v &&
      typeof v.secret === "string" &&
      typeof v.org === "string" &&
      typeof v.namespace === "string" &&
      named(v.org, v.namespace)
    ) {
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
