import { unseal } from "./lib/sessionVault";
import { claimsFromToken } from "./lib/boot";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearToken,
  onTokenStored,
  onSignInRejected,
  post,
  refreshSession,
  restoreSession,
  signOut,
  setSession,
  setToken,
  storedToken,
  whoami,
} from "./api";

// A password sign-in's session: the access token lives an hour and its refresh token, kept
// beside it, replaces it before it ends. Fails if a call goes with a token about to be
// refused, if two calls or two tabs spend the refresh token twice (which ends the session),
// if a refused refresh leaves the page on a dead session, or if a refresh no one answered
// throws a live session away.

const HOUR = 3600;

function jwt(payload: Record<string, unknown>): string {
  const b64 = (s: string) => btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64(JSON.stringify({ alg: "HS256" }))}.${b64(JSON.stringify(payload))}.sig`;
}

/** A session token issued `age` seconds ago that lives an hour. */
function sessionToken(age: number, sid = "s1"): string {
  const now = Math.floor(Date.now() / 1000);
  return jwt({ sub: "alice", org: "acme", sid, fps: true, cl: "dashboard", iat: now - age, exp: now - age + HOUR });
}

type Answer = { status: number; body?: unknown };

/** fetch answering `/oauth/token` and any other path from its own queue, in order. */
function stubServer(answers: { token?: Answer[]; call?: Answer[] }) {
  const token = [...(answers.token ?? [])];
  const call = [...(answers.call ?? [{ status: 200, body: {} }])];
  const fetchMock = vi.fn(async (url: string, _init?: RequestInit) => {
    const next = url === "/oauth/token" ? token.shift() : (call.shift() ?? { status: 200, body: {} });
    if (!next) throw new Error(`no answer left for ${url}`);
    return new Response(JSON.stringify(next.body ?? {}), { status: next.status });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

// jsdom has no IndexedDB. Give both tabs the same non-exportable key.
const { webcrypto } = await vi.importActual<{ webcrypto: Crypto }>("node:crypto");
const shared = webcrypto.subtle.generateKey({ name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
vi.mock("./lib/browserKey", () => ({ browserKey: () => shared }));

async function held() {
  const record = localStorage.getItem("loom_session_v1");
  if (!record) return null;
  const { access, refresh } = await unseal(record);
  return refresh ? { sid: claimsFromToken(access)?.session, token: refresh } : null;
}

function bearer(init: RequestInit | undefined): string {
  return String((init?.headers as Record<string, string>).Authorization);
}

beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal("crypto", webcrypto);
  vi.stubGlobal("indexedDB", {});
});
afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe("a password sign-in's session", () => {
  it("keeps its refresh token beside the token, and a token stored on its own drops it", async () => {
    const access = sessionToken(0);
    await setSession(access, "refresh-1");
    expect(storedToken()).toBe(access);
    expect(JSON.stringify({ ...localStorage, ...sessionStorage })).not.toContain(access);
    expect(JSON.stringify({ ...localStorage, ...sessionStorage })).not.toContain("refresh-1");
    expect(await held()).toEqual({ sid: "s1", token: "refresh-1" });
    // A sign-in link's or a pasted token never refreshes with another session's token.
    await setToken("pasted");
    expect(await held()).toBeNull();
    // An older server's answer carries none, and its token names no session.
    await setSession(sessionToken(0), undefined);
    expect(await held()).toBeNull();
    await setSession(jwt({ sub: "alice", org: "acme" }), "refresh-1");
    expect(await held()).toBeNull();
  });

  it("restores a sealed session after reload and drops it on sign-out", async () => {
    const access = sessionToken(0);
    await setSession(access, "refresh-1");
    vi.resetModules();
    const tab = await import("./api");
    await tab.restoreSession();
    expect(tab.storedToken()).toBe(access);
    const fetch = stubServer({});
    expect(signOut()).toBe(true);
    expect(tab.storedToken()).toBeNull();
    expect(localStorage.getItem("loom_session_v1")).toBeNull();
    expect(String(fetch.mock.calls[0][1]?.body)).toContain("token=refresh-1");
  });

  it("a tab clearing its refused session leaves a newer one in place before the storage event", async () => {
    await setSession(sessionToken(0), "refresh-1");
    vi.resetModules();
    const tab = await import("./api");
    await tab.restoreSession();
    const fresh = sessionToken(0, "s2");
    await tab.setSession(fresh, "refresh-2");
    clearToken();
    await restoreSession();
    expect(storedToken()).toBe(fresh);
    expect(await held()).toEqual({ sid: "s2", token: "refresh-2" });
  });

  it("a sign-out from an older tab ends the sealed session even if this tab missed the event", async () => {
    await setSession(sessionToken(0), "refresh-1");
    localStorage.setItem("loom_signed_out_v1", "1");
    vi.resetModules();
    const tab = await import("./api");
    await tab.restoreSession();
    expect(tab.storedToken()).toBeNull();
    expect(localStorage.getItem("loom_session_v1")).toBeNull();
  });

  it("a sign-in by an older tab replaces the sealed session", async () => {
    await setSession(sessionToken(0), "refresh-1");
    const next = sessionToken(0, "s2");
    const off = onTokenStored(vi.fn());
    try {
      localStorage.setItem("loom_token_v1", next);
      window.dispatchEvent(new StorageEvent("storage", { key: "loom_token_v1", newValue: next }));
      expect(storedToken()).toBe(next);
      localStorage.removeItem("loom_token_v1");
      expect(storedToken()).toBeNull();
      expect(localStorage.getItem("loom_session_v1")).toBeNull();
    } finally {
      off();
    }
  });

  it("keeps a session in memory alone when key storage is unavailable", async () => {
    vi.stubGlobal("indexedDB", undefined);
    const access = sessionToken(0);
    await setSession(access, "refresh-1");
    expect(storedToken()).toBe(access);
    expect(JSON.stringify(localStorage)).not.toContain(access);
    expect(JSON.stringify(localStorage)).not.toContain("refresh-1");
    vi.resetModules();
    const tab = await import("./api");
    await tab.restoreSession();
    expect(tab.storedToken()).toBeNull();
  });

  it("seals both parts of an existing session and refuses a damaged record", async () => {
    const access = sessionToken(0);
    localStorage.setItem("loom_token_v1", access);
    localStorage.setItem("loom_refresh_v1", "s1 refresh-1");
    await restoreSession();
    expect(await held()).toEqual({ sid: "s1", token: "refresh-1" });
    expect(localStorage.getItem("loom_token_v1")).toBeNull();
    expect(localStorage.getItem("loom_refresh_v1")).toBeNull();
    localStorage.setItem("loom_session_v1", "invalid");
    await restoreSession();
    expect(storedToken()).toBeNull();
  });

  // Fails if an older dashboard's sign-in, which stores its token and leaves the refresh token
  // in place, gets that token refreshed into the session the refresh token belongs to, which
  // may be another person's.
  it("never refreshes a token with the refresh token of another session", async () => {
    const ended = vi.fn();
    onSignInRejected(ended);
    await setSession(sessionToken(HOUR - 60, "s1"), "refresh-1");
    localStorage.setItem("loom_token_v1", sessionToken(HOUR - 60, "s2"));
    const fetchMock = stubServer({
      call: [
        { status: 200, body: {} },
        { status: 401, body: { detail: { code: "AUTH_INVALID", message: "token expired" } } },
      ],
    });
    await post("/v1/memory.list", { org: "acme" });
    await expect(post("/v1/memory.list", { org: "acme" })).rejects.toMatchObject({ status: 401 });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/memory.list", "/v1/memory.list"]);
    expect(ended).toHaveBeenCalledTimes(1);
  });

  it("refreshes a token near its end before the call, which goes with the next one", async () => {
    const fresh = sessionToken(0);
    await setSession(sessionToken(HOUR - 300), "refresh-1");
    const fetchMock = stubServer({
      token: [{ status: 200, body: { access_token: fresh, refresh_token: "refresh-2" } }],
    });
    await post("/v1/memory.list", { org: "acme" });
    const [[url, init], [callUrl, callInit]] = fetchMock.mock.calls;
    expect(url).toBe("/oauth/token");
    expect(Object.fromEntries(new URLSearchParams(String(init?.body)))).toEqual({
      grant_type: "refresh_token",
      refresh_token: "refresh-1",
      client_id: "loom-dashboard",
    });
    expect(callUrl).toBe("/v1/memory.list");
    expect(bearer(callInit)).toBe(`Bearer ${fresh}`);
    expect(storedToken()).toBe(fresh);
    expect(await held()).toEqual({ sid: "s1", token: "refresh-2" });
  });

  it("refreshes nothing while the token has most of its life left", async () => {
    const kept = sessionToken(60);
    await setSession(kept, "refresh-1");
    const fetchMock = stubServer({});
    await post("/v1/memory.list", { org: "acme" });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/memory.list"]);
    expect(storedToken()).toBe(kept);
  });

  it("spends its refresh token once for calls that start together", async () => {
    await setSession(sessionToken(HOUR - 60), "refresh-1");
    const fetchMock = stubServer({
      token: [{ status: 200, body: { access_token: sessionToken(0), refresh_token: "refresh-2" } }],
      call: [
        { status: 200, body: {} },
        { status: 200, body: {} },
      ],
    });
    await Promise.all([post("/v1/memory.list", { org: "acme" }), post("/v1/memory.keys", { org: "acme" })]);
    expect(fetchMock.mock.calls.filter(([url]) => url === "/oauth/token")).toHaveLength(1);
  });

  it("takes the token another tab refreshed meanwhile instead of spending the refresh token again", async () => {
    await setSession(sessionToken(HOUR - 60), "refresh-2");
    const fetchMock = stubServer({});
    expect(await refreshSession("the-token-this-tab-held")).toBe("fresh");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refreshes once when the server refuses the token early, and the call goes again", async () => {
    const ended = vi.fn();
    onSignInRejected(ended);
    const fresh = sessionToken(0, "s1");
    await setSession(sessionToken(60), "refresh-1");
    const fetchMock = stubServer({
      token: [{ status: 200, body: { access_token: fresh, refresh_token: "refresh-2" } }],
      call: [
        { status: 401, body: { detail: { code: "AUTH_INVALID", message: "token expired" } } },
        { status: 200, body: {} },
      ],
    });
    await post("/v1/memory.list", { org: "acme" });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/memory.list", "/oauth/token", "/v1/memory.list"]);
    expect(bearer(fetchMock.mock.calls[2][1])).toBe(`Bearer ${fresh}`);
    expect(ended).not.toHaveBeenCalled();
  });

  it("ends the page's session when its refresh is refused, dropping the refresh token", async () => {
    const ended = vi.fn();
    onSignInRejected(ended);
    await setSession(sessionToken(HOUR + 10), "refresh-1"); // ran out while the browser was away
    stubServer({
      token: [{ status: 400, body: { error: "invalid_grant", error_description: "this session has ended" } }],
      call: [{ status: 401, body: { detail: { code: "AUTH_INVALID", message: "token expired" } } }],
    });
    await expect(post("/v1/memory.list", { org: "acme" })).rejects.toMatchObject({ status: 401, sessionEnded: true });
    expect(await held()).toBeNull();
    expect(ended).toHaveBeenCalledTimes(1);
  });

  it("keeps its refresh token when the server cannot answer the refresh", async () => {
    const kept = sessionToken(HOUR - 60);
    await setSession(kept, "refresh-1");
    const fetchMock = stubServer({ token: [{ status: 503, body: { error: "temporarily_unavailable" } }] });
    await post("/v1/memory.list", { org: "acme" });
    expect(bearer(fetchMock.mock.calls[1][1])).toBe(`Bearer ${kept}`);
    expect(await held()).toEqual({ sid: "s1", token: "refresh-1" });
  });

  // Fails if a refresh that found the server away, for a token that already ran out, ends a
  // session that still lives on the server and throws its refresh token away.
  it("keeps the session when the refresh of a token that ran out gets no answer", async () => {
    const ended = vi.fn();
    onSignInRejected(ended);
    await setSession(sessionToken(HOUR + 10), "refresh-1");
    stubServer({
      token: [
        { status: 503, body: { error: "temporarily_unavailable" } },
        { status: 502, body: {} },
      ],
      call: [{ status: 401, body: { detail: { code: "AUTH_INVALID", message: "token expired" } } }],
    });
    await expect(post("/v1/memory.list", { org: "acme" })).rejects.toMatchObject({
      status: 503,
      code: "AUTH_UNAVAILABLE",
      sessionEnded: false,
    });
    expect(ended).not.toHaveBeenCalled();
    expect(await held()).toEqual({ sid: "s1", token: "refresh-1" });
  });

  // Fails if a refusal that leaves the token unspent (a suspended org, a limit) drops it.
  it("drops its refresh token only when the server says the session ended", async () => {
    await setSession(sessionToken(HOUR - 60), "refresh-1");
    stubServer({ token: [{ status: 403, body: { error: "access_denied" } }] });
    await post("/v1/memory.list", { org: "acme" });
    expect(await held()).toEqual({ sid: "s1", token: "refresh-1" });
  });

  // Fails if a call sent as the page goes away waits for a refresh, whose answer the page
  // would not live to keep.
  it("sends a call made as the page goes away without refreshing first", async () => {
    const kept = sessionToken(HOUR - 60);
    await setSession(kept, "refresh-1");
    const fetchMock = stubServer({});
    await post("/v1/memory.list", { org: "acme" }, undefined, { keepalive: true });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/memory.list"]);
    expect(bearer(fetchMock.mock.calls[0][1])).toBe(`Bearer ${kept}`);
  });

  it("refreshes, as whoami asks at boot, a token that ran out while the browser was away", async () => {
    const fresh = sessionToken(0);
    await setSession(sessionToken(2 * HOUR), "refresh-1");
    const fetchMock = stubServer({
      token: [{ status: 200, body: { access_token: fresh, refresh_token: "refresh-2" } }],
      call: [
        { status: 200, body: { authenticated: false } },
        { status: 200, body: { authenticated: true, subject: "alice" } },
      ],
    });
    expect(await whoami(storedToken())).toMatchObject({ authenticated: true, subject: "alice" });
    expect(storedToken()).toBe(fresh);
    expect(bearer(fetchMock.mock.calls[2][1])).toBe(`Bearer ${fresh}`);
  });

  it("answers whoami unavailable, keeping the session, when that refresh gets no answer", async () => {
    await setSession(sessionToken(2 * HOUR), "refresh-1");
    stubServer({
      token: [{ status: 503, body: {} }],
      call: [{ status: 200, body: { authenticated: false } }],
    });
    await expect(whoami(storedToken())).rejects.toMatchObject({ status: 503 });
    expect(await held()).toEqual({ sid: "s1", token: "refresh-1" });
  });

  it("refreshes nothing for a token stored with no refresh token", async () => {
    await setToken(sessionToken(2 * HOUR));
    const fetchMock = stubServer({ call: [{ status: 200, body: { authenticated: false } }] });
    expect(await whoami(storedToken())).toEqual({ authenticated: false });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/whoami"]);
  });
});

// Fails if two tabs of a browser with no Web Locks (a page served over plain HTTP from
// another host) both spend the refresh token: the second spend ends the session.
describe("two tabs of a browser without Web Locks", () => {
  it("refresh once between them, the second tab taking the first one's token", async () => {
    expect(globalThis.navigator?.locks).toBeUndefined();
    await setSession(sessionToken(HOUR - 60), "refresh-1");
    const fresh = sessionToken(0);
    const fetchMock = stubServer({
      token: [{ status: 200, body: { access_token: fresh, refresh_token: "refresh-2" } }],
    });
    vi.resetModules();
    const otherTab = await import("./api");
    const stale = storedToken() ?? "";
    const answers = await Promise.all([refreshSession(stale), otherTab.refreshSession(stale)]);
    expect(answers).toEqual(["fresh", "fresh"]);
    expect(fetchMock.mock.calls.filter(([url]) => url === "/oauth/token")).toHaveLength(1);
    await restoreSession();
    expect(storedToken()).toBe(fresh);
    expect(localStorage.getItem("loom_refresh_v1_turn")).toBeNull();
  });
});
