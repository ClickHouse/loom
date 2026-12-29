import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { keepFresh, onSignInRejected, post, refreshSession, setSession, setToken, storedToken } from "./api";

// A password sign-in's session: the access token lives an hour and its refresh token, kept
// beside it, replaces it before it ends. Fails if a call goes with a token about to be
// refused, if two calls spend the refresh token twice (which ends the session), or if a
// refused refresh leaves the page on a dead session.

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

/** The refresh token stored beside the token, after the session it refreshes. */
function held(): { sid: string; token: string } | null {
  const stored = localStorage.getItem("loom_refresh_v1");
  if (stored === null) return null;
  const [sid, token] = stored.split(" ");
  return { sid, token };
}

function bearer(init: RequestInit | undefined): string {
  return String((init?.headers as Record<string, string>).Authorization);
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe("a password sign-in's session", () => {
  it("keeps its refresh token beside the token, and a token stored on its own drops it", () => {
    const access = sessionToken(0);
    setSession(access, "refresh-1");
    expect(localStorage.getItem("loom_token_v1")).toBe(access);
    expect(held()).toEqual({ sid: "s1", token: "refresh-1" });
    // A sign-in link's or a pasted token never refreshes with another session's token.
    setToken("pasted");
    expect(held()).toBeNull();
    // An older server's answer carries none, and its token names no session.
    setSession(sessionToken(0), undefined);
    expect(held()).toBeNull();
    setSession(jwt({ sub: "alice", org: "acme" }), "refresh-1");
    expect(held()).toBeNull();
  });

  // Fails if an older dashboard's sign-in, which stores its token and leaves the refresh token
  // in place, gets that token refreshed into the session the refresh token belongs to, which
  // may be another person's.
  it("never refreshes a token with the refresh token of another session", async () => {
    const ended = vi.fn();
    onSignInRejected(ended);
    setSession(sessionToken(HOUR - 60, "s1"), "refresh-1");
    localStorage.setItem("loom_token_v1", sessionToken(HOUR - 60, "s2"));
    const fetchMock = stubServer({
      call: [
        { status: 200, body: {} },
        { status: 401, body: { detail: { code: "AUTH_INVALID", message: "token expired" } } },
      ],
    });
    await keepFresh();
    await post("/v1/memory.list", { org: "acme" });
    await expect(post("/v1/memory.list", { org: "acme" })).rejects.toMatchObject({ status: 401 });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/memory.list", "/v1/memory.list"]);
    expect(ended).toHaveBeenCalledTimes(1);
  });

  it("refreshes a token near its end before the call, which goes with the next one", async () => {
    const fresh = sessionToken(0);
    setSession(sessionToken(HOUR - 300), "refresh-1");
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
    expect(held()).toEqual({ sid: "s1", token: "refresh-2" });
  });

  it("refreshes nothing while the token has most of its life left", async () => {
    const kept = sessionToken(60);
    setSession(kept, "refresh-1");
    const fetchMock = stubServer({});
    await post("/v1/memory.list", { org: "acme" });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/memory.list"]);
    expect(storedToken()).toBe(kept);
  });

  it("spends its refresh token once for calls that start together", async () => {
    setSession(sessionToken(HOUR - 60), "refresh-1");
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
    setSession(sessionToken(HOUR - 60), "refresh-2");
    const fetchMock = stubServer({});
    expect(await refreshSession("the-token-this-tab-held")).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refreshes once when the server refuses the token early, and the call goes again", async () => {
    const ended = vi.fn();
    onSignInRejected(ended);
    const fresh = sessionToken(0, "s1");
    setSession(sessionToken(60), "refresh-1");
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
    setSession(sessionToken(HOUR + 10), "refresh-1"); // ran out while the browser was away
    stubServer({
      token: [{ status: 400, body: { error: "invalid_grant", error_description: "this session has ended" } }],
      call: [{ status: 401, body: { detail: { code: "AUTH_INVALID", message: "token expired" } } }],
    });
    await expect(post("/v1/memory.list", { org: "acme" })).rejects.toMatchObject({ status: 401, sessionEnded: true });
    expect(held()).toBeNull();
    expect(ended).toHaveBeenCalledTimes(1);
  });

  it("keeps its refresh token when the server cannot answer the refresh", async () => {
    const kept = sessionToken(HOUR - 60);
    setSession(kept, "refresh-1");
    const fetchMock = stubServer({ token: [{ status: 503, body: { error: "temporarily_unavailable" } }] });
    await post("/v1/memory.list", { org: "acme" });
    expect(bearer(fetchMock.mock.calls[1][1])).toBe(`Bearer ${kept}`);
    expect(held()).toEqual({ sid: "s1", token: "refresh-1" });
  });

  it("refreshes at boot a token that ran out while the browser was away", async () => {
    const fresh = sessionToken(0);
    setSession(sessionToken(2 * HOUR), "refresh-1");
    stubServer({ token: [{ status: 200, body: { access_token: fresh, refresh_token: "refresh-2" } }] });
    await keepFresh();
    expect(storedToken()).toBe(fresh);
  });

  it("refreshes nothing for a token stored with no refresh token", async () => {
    setToken(sessionToken(2 * HOUR));
    const fetchMock = stubServer({});
    await keepFresh();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
