import { afterEach, describe, expect, it, vi } from "vitest";
import { setToken, signedOut, signOut } from "../api";

function jwt(payload: Record<string, unknown>): string {
  const b64 = (s: string) => btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64(JSON.stringify({ alg: "HS256" }))}.${b64(JSON.stringify(payload))}.sig`;
}

function sent(fetch: ReturnType<typeof vi.fn>): [string, RequestInit] {
  expect(fetch).toHaveBeenCalledTimes(1);
  return fetch.mock.calls[0] as unknown as [string, RequestInit];
}

describe("sign out", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("forgets the token at once and never waits for the server", () => {
    const fetch = vi.fn(() => new Promise<Response>(() => {})); // a request that never answers
    vi.stubGlobal("fetch", fetch);
    setToken(jwt({ sub: "alice", sid: "s1" }));
    expect(signOut()).toBe(true); // returns at once, having signed this person out
    expect(localStorage.getItem("loom_token_v1")).toBeNull();
    const [, init] = sent(fetch);
    expect(init.keepalive).toBe(true);
    expect(init.signal).toBeInstanceOf(AbortSignal);
  });

  it("ends a sign-in session's token at the OAuth revocation endpoint", () => {
    const fetch = vi.fn(async () => new Response(null, { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const token = jwt({ sub: "alice", sid: "s1" });
    setToken(token);
    signOut();
    const [url, init] = sent(fetch);
    expect(url).toBe("/oauth/revoke");
    expect(init.method).toBe("POST");
    const form = new URLSearchParams(String(init.body));
    expect(form.get("token")).toBe(token);
    expect(form.get("client_id")).toBe("loom-dashboard");
  });

  it.each([
    ["a password sign-in's", { sub: "alice", cl: "dashboard" }],
    ["a minted", { sub: "ci" }],
  ])("signs %s token out at the server, sending it as the bearer", (_kind, claims) => {
    const fetch = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetch);
    const token = jwt(claims);
    setToken(token);
    expect(signOut()).toBe(true);
    expect(localStorage.getItem("loom_token_v1")).toBeNull();
    const [url, init] = sent(fetch);
    expect(url).toBe("/v1/auth/logout");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("Authorization")).toBe(`Bearer ${token}`);
    expect(init.body).toBeUndefined(); // the token rides the header only, never a body or URL
    expect(init.keepalive).toBe(true);
    expect(init.signal).toBeInstanceOf(AbortSignal);
  });

  it.each([
    ["the server refuses the token already", () => Promise.resolve(new Response("{}", { status: 401 }))],
    ["the server cannot record the sign-out", () => Promise.resolve(new Response("{}", { status: 503 }))],
    ["the request fails", () => Promise.reject(new TypeError("offline"))],
  ])("leaves the browser signed out when %s", async (_case, answer) => {
    const fetch = vi.fn(answer);
    vi.stubGlobal("fetch", fetch);
    setToken(jwt({ sub: "alice", cl: "dashboard" }));
    expect(signOut()).toBe(true);
    await Promise.resolve(); // the answer settles; a rejection is caught, never thrown
    expect(localStorage.getItem("loom_token_v1")).toBeNull();
    expect(signedOut()).toBe(true);
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});
