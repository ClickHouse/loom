// A password sign-in's session refresh: the exchange at the token endpoint, and the turn each
// tab of this browser takes, since a refresh token spent twice ends its session (reuse
// detection). Loaded on the first refresh (`api.refreshSession`), not with the shell.
import { isRecord } from "./guards";
import { wait } from "./wait";

/** The token endpoint's answer to a refresh: the next tokens; `refused`, the session ended
 *  (signed out, revoked, its token spent elsewhere); or `unanswered`, which keeps the refresh
 *  token for the next try (the server or the network away, a limit, a suspended org). */
export type Exchanged = { access: string; refresh: string | null } | "refused" | "unanswered";

export async function exchange(refresh: string, clientId: string, signal?: AbortSignal): Promise<Exchanged> {
  let r: Response;
  try {
    r = await fetch("/oauth/token", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ grant_type: "refresh_token", refresh_token: refresh, client_id: clientId }),
      signal,
    });
  } catch {
    return "unanswered";
  }
  const body: unknown = await r.json().catch(() => null);
  // Only `invalid_grant` says the session ended: a suspended org's refusal leaves the token
  // unspent for the org's return, and a limit or a proxy's error says nothing of it.
  if (!r.ok) return r.status === 400 && isRecord(body) && body.error === "invalid_grant" ? "refused" : "unanswered";
  if (!isRecord(body) || typeof body.access_token !== "string") return "unanswered";
  return { access: body.access_token, refresh: typeof body.refresh_token === "string" ? body.refresh_token : null };
}

// How long a tab holds the turn where the browser has no Web Locks: past a refresh's own
// deadline (`api.boundedSignal`, 60 s), so the turn never passes on while a refresh runs.
const TURN_MS = 75_000;
// How long a tab that took a free turn waits before trusting it: another tab that found it
// free at the same moment wrote its own, and the later write stands.
const SETTLE_MS = 100;
const POLL_MS = 250;
const TAB = Math.random().toString(36).slice(2);

/** Run `fn` while no other tab of this browser runs one under `name`: under a Web Lock, or,
 *  where the browser has none (a page served over plain HTTP from another host), under a
 *  turn kept in local storage, which a tab that crashed holding it gives up after TURN_MS. */
export function oneTabAtATime<T>(name: string, fn: () => Promise<T>): Promise<T> {
  const locks: LockManager | undefined = globalThis.navigator?.locks;
  // `request` settles with the callback's promise settled, which its typing leaves nested.
  return locks ? locks.request(name, fn).then((done) => done) : underTurn(`${name}_turn`, fn);
}

async function underTurn<T>(key: string, fn: () => Promise<T>): Promise<T> {
  const mine = `${TAB} `;
  for (;;) {
    const [holder, until] = (localStorage.getItem(key) ?? "").split(" ");
    if (!holder || !(Number(until) > Date.now())) {
      localStorage.setItem(key, `${mine}${Date.now() + TURN_MS}`);
      await wait(SETTLE_MS);
      if (localStorage.getItem(key)?.startsWith(mine)) {
        try {
          return await fn();
        } finally {
          if (localStorage.getItem(key)?.startsWith(mine)) localStorage.removeItem(key);
        }
      }
    }
    await wait(POLL_MS);
  }
}
