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
  } catch {
    /* no session storage: the card holds it until the page goes */
  }
  return link;
}
