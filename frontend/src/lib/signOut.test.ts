import { afterEach, describe, expect, it, vi } from "vitest";
import { setSession, setToken, signOut, storedToken } from "../api";

function jwt(payload: Record<string, unknown>): string {
  const b64 = (s: string) => btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64(JSON.stringify({ alg: "HS256" }))}.${b64(JSON.stringify(payload))}.sig`;
}

describe("sign out", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("forgets the token at once and never waits for the server", async () => {
    const fetch = vi.fn(() => new Promise<Response>(() => {})); // a request that never answers
    vi.stubGlobal("fetch", fetch);
    await setToken(jwt({ sub: "alice", sid: "s1" }));
    expect(signOut()).toBe(true); // returns at once, having signed this person out
    expect(storedToken()).toBeNull();
    expect(localStorage.getItem("loom_session_v1")).toBeNull();
    const [, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.keepalive).toBe(true);
    expect(init.signal).toBeInstanceOf(AbortSignal);
  });

  // Fails if a password sign-in's session outlives its sign-out: its refresh token ends it,
  // even once the access token ran out.
  it("ends a password sign-in's session through its refresh token", async () => {
    const fetch = vi.fn(() => new Promise<Response>(() => {}));
    vi.stubGlobal("fetch", fetch);
    await setSession(jwt({ sub: "alice", sid: "s1", fps: true }), "refresh-1");
    expect(signOut()).toBe(true);
    expect(storedToken()).toBeNull();
    expect(localStorage.getItem("loom_session_v1")).toBeNull();
    expect(localStorage.getItem("loom_refresh_v1")).toBeNull();
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/oauth/revoke");
    expect(Object.fromEntries(new URLSearchParams(String(init.body)))).toEqual({
      token: "refresh-1",
      client_id: "loom-dashboard",
    });
  });

  it("only forgets a pasted token that is not a sign-in session's", async () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    await setToken(jwt({ sub: "ci" }));
    signOut();
    expect(fetch).not.toHaveBeenCalled();
    expect(storedToken()).toBeNull();
    expect(localStorage.getItem("loom_session_v1")).toBeNull();
  });
});
