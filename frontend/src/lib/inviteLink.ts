// An invitation link (`/spaces#invite=<secret>&org=…&namespace=…`), taken out of the address
// into this tab's session: by the sign-in gate as a single sign-on starts (the identity
// provider's round trip drops the fragment), else by Namespaces in your org, which offers to
// accept it. A password sign-in reloads the page, fragment and all.

/** The session key for an invitation link's `{ secret, org, namespace }`. */
export const INVITE_LINK = "loom_invite_v1";

export interface InviteLink {
  secret: string;
  org: string;
  namespace: string;
}

/** Take an invitation link out of the address into this tab's session. */
export function takeInviteLink(): void {
  const { hash, pathname, search } = window.location;
  if (!hash.startsWith("#invite=")) return;
  history.replaceState(history.state, "", pathname + search);
  const p = new URLSearchParams(hash.slice(1));
  const link = { secret: p.get("invite"), org: p.get("org"), namespace: p.get("namespace") };
  try {
    if (link.secret && link.org && link.namespace) sessionStorage.setItem(INVITE_LINK, JSON.stringify(link));
  } catch {
    /* no session storage: the link is opened again once signed in */
  }
}
