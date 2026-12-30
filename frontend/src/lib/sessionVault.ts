import { claimsFromToken, tokenPayload } from "./boot";
import type { Refreshed } from "../api";
import { KEY_TOKEN, KEY_SESSION, KEY_REFRESH, KEY_SIGNED_OUT, DASHBOARD_CLIENT, signedOut } from "./sessionKeys";
import { browserKey } from "./browserKey";

let key: Promise<CryptoKey> | undefined;

type Session = { access: string; refresh: string | null };

async function seal(session: Session): Promise<string> {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const bytes = new TextEncoder().encode(JSON.stringify(session));
  const encrypted = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, await (key ??= browserKey()), bytes);
  return btoa(String.fromCharCode(...iv, ...new Uint8Array(encrypted)));
}

export async function unseal(value: string): Promise<Session> {
  const bytes = Uint8Array.from(atob(value), (c) => c.charCodeAt(0));
  const clear = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: bytes.slice(0, 12) },
    await (key ??= browserKey()),
    bytes.slice(12),
  );
  return JSON.parse(new TextDecoder().decode(clear));
}

// The sealed pair is one storage write. A different value means another tab has
// changed the session, even if its storage event has not arrived yet.
let held: (Session & { record: string }) | null = null;

export function current(): Session | null {
  const access = localStorage.getItem(KEY_TOKEN);
  if (access) {
    const [sid, refresh] = (localStorage.getItem(KEY_REFRESH) ?? "").split(" ");
    return { access, refresh: sid && claimsFromToken(access)?.session === sid ? refresh || null : null };
  }
  return held && !signedOut() && localStorage.getItem(KEY_SESSION) === held.record ? held : null;
}

export async function setSession(access: string, refresh: string | null | undefined): Promise<boolean> {
  const before = localStorage.getItem(KEY_SESSION);
  const previous = localStorage.getItem(KEY_TOKEN);
  const wasOut = signedOut();
  const clean = access.replace(/\s+/g, "");
  const session = { access: clean, refresh: claimsFromToken(clean)?.session ? refresh || null : null };
  let record: string | undefined;
  if (globalThis.crypto?.subtle && typeof indexedDB !== "undefined") {
    try {
      record = await seal(session);
    } catch {
      // A browser that cannot keep its key keeps the session only in this tab.
    }
  }
  if (
    localStorage.getItem(KEY_SESSION) !== before ||
    localStorage.getItem(KEY_TOKEN) !== previous ||
    signedOut() !== wasOut
  )
    return false;
  const id = record ?? `tab:${crypto.getRandomValues(new Uint32Array(4)).join("-")}`;
  localStorage.setItem(KEY_SESSION, id);
  held = { ...session, record: id };
  localStorage.removeItem(KEY_TOKEN);
  localStorage.removeItem(KEY_REFRESH);
  localStorage.removeItem(KEY_SIGNED_OUT);
  return true;
}

/** Open the session at boot, on another tab's change and inside the refresh lock. */
export async function restoreSession(): Promise<void> {
  if (signedOut() && !localStorage.getItem(KEY_TOKEN)) {
    localStorage.removeItem(KEY_SESSION);
    localStorage.removeItem(KEY_REFRESH);
    held = null;
    return;
  }
  const previous = current();
  if (previous && localStorage.getItem(KEY_TOKEN)) {
    await setSession(previous.access, previous.refresh);
  }
  for (;;) {
    const record = localStorage.getItem(KEY_SESSION);
    if (record === held?.record) return;
    if (!record || record.startsWith("tab:")) {
      held = null;
      return;
    }
    try {
      const session = await unseal(record);
      if (localStorage.getItem(KEY_SESSION) !== record) continue;
      held = { ...session, record };
    } catch {
      if (localStorage.getItem(KEY_SESSION) !== record) continue;
      held = null;
    }
    return;
  }
}

export function refreshFor(t: string | null): string | null {
  const session = current();
  return t && session?.access === t ? session.refresh : null;
}

export function clearToken(): void {
  const record = localStorage.getItem(KEY_SESSION);
  // A refusal here must never clear a replacement this tab has not opened.
  if (record && record === held?.record) localStorage.removeItem(KEY_SESSION);
  held = null;
  localStorage.removeItem(KEY_REFRESH);
  localStorage.removeItem(KEY_TOKEN);
}

export let clockSkewMs = 0;

export async function refreshOnce(
  stale: string,
  exchange: typeof import("./sessionRefresh").exchange,
  signal: AbortSignal | undefined,
): Promise<Refreshed> {
  await restoreSession();
  // Another tab refreshed while this one waited its turn: its token is the session's.
  if (current()?.access !== stale) return current()?.access ? "fresh" : "ended";
  const refresh = refreshFor(stale);
  if (!refresh) return "ended";
  const got = await exchange(refresh, DASHBOARD_CLIENT, signal);
  if (got === "unanswered") return got;
  if (got === "refused") {
    if (refreshFor(stale) === refresh) await setSession(stale, null);
    return "ended";
  }
  // A sign-out or another sign-in here while the refresh ran: that change stands.
  if (current()?.access !== stale) return "ended";
  const iat = tokenPayload(got.access)?.iat;
  if (typeof iat === "number") clockSkewMs = iat * 1000 - Date.now();
  return (await setSession(got.access, got.refresh)) ? "fresh" : "ended";
}

export function storageChanged(e: StorageEvent, fn: (token: string | null, before: string | null) => void): void {
  // A tab running the previous build changes only the separate token keys.
  if (e.key === KEY_TOKEN && e.newValue && e.newValue === localStorage.getItem(KEY_TOKEN)) {
    localStorage.removeItem(KEY_SESSION);
    held = null;
  }
  if (e.key === KEY_SIGNED_OUT && e.newValue && signedOut()) {
    localStorage.removeItem(KEY_SESSION);
    fn(null, held?.access ?? null);
  } else if (e.key === KEY_SESSION || e.key === null) {
    const before = held?.access ?? null;
    void restoreSession().then(() => fn(current()?.access ?? null, before));
  } else if (e.key === KEY_TOKEN && (e.newValue || !localStorage.getItem(KEY_SESSION))) {
    fn(current()?.access ?? null, e.oldValue);
  }
}
