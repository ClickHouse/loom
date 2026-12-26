import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { inspect } from "node:util";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
import { LoomClient } from "./client.js";
import {
  DelegatedToken,
  Delegation,
  type DelegationOptions,
  type GrantStore,
  MemoryGrantStore,
  type TokenForOptions,
} from "./delegation.js";
import { AuthError, BackendUnavailable, DelegationRequired, NotAppliedError } from "./errors.js";
import { MachineLogin } from "./machine.js";
import type { FetchLike } from "./transport.js";

const BASE = "http://loom.test";
const RETURN = "https://bot.example/loom/return";
const PERSON = "ada@example.com";
/** A login handle: no address, so no person assertion names it. */
const HANDLE = "ada-handle";
const JWT = "urn:ietf:params:oauth:token-type:jwt";
const REFRESH = "urn:ietf:params:oauth:token-type:refresh_token";

function requiredAnswer(link = ""): Answer {
  return {
    status: 400,
    body: {
      error: "invalid_grant",
      error_description: "not live",
      reason: "delegation_required",
      ...(link ? { consent_link: link } : {}),
    },
  };
}

type Answer = { status: number; body: Record<string, unknown> };

/**
 * The token endpoint and `delegation.consent_link`, which echoes the audiences it signed unless
 * `older`, a server a release behind: every request is recorded.
 */
function server(token: Answer[] = [], older = false) {
  const forms: Record<string, string>[] = [];
  const links: Record<string, unknown>[] = [];
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (url === `${BASE}/oauth/token`) {
      forms.push(Object.fromEntries(new URLSearchParams(String(init.body))));
      const a = token.shift() ?? { status: 500, body: {} };
      return new Response(JSON.stringify(a.body), { status: a.status });
    }
    expect(url).toBe(`${BASE}/v1/delegation.consent_link`);
    const sent = JSON.parse(String(init.body));
    links.push(sent);
    const echo = older ? {} : { audiences: sent.audiences ?? [] };
    return Response.json({ url: `${BASE}/oauth/delegate?state=s${links.length}`, expires_at: "-", ...echo });
  });
  return { forms, links, fetch };
}

function bot(fetch: (url: string, init: RequestInit) => Promise<Response>, key = true): LoomClient {
  const login = new MachineLogin({
    baseUrl: BASE,
    clientId: "triage-bot",
    key: key ? { source: "LOOM_CLIENT_KEY", value: "unused" } : undefined,
    fetch,
  });
  vi.spyOn(login, "clientAssertion").mockResolvedValue("key-proof");
  vi.spyOn(login, "personAssertion").mockImplementation(async (email) => `person-proof:${email}`);
  vi.spyOn(login, "token").mockResolvedValue("bot-token");
  return new LoomClient({ baseUrl: BASE, tokenProvider: login, fetch: fetch as unknown as FetchLike });
}

function challenge(verifier: string): string {
  return createHash("sha256").update(verifier).digest("base64url");
}

function issued(token = "at1", more: Record<string, unknown> = {}): Answer {
  return {
    status: 200,
    body: {
      access_token: token,
      token_type: "Bearer",
      expires_in: 300,
      consent_expires_at: "2027-01-20T00:00:00.000Z",
      ...more,
    },
  };
}

function withGrant(): MemoryGrantStore {
  const store = new MemoryGrantStore();
  store.put(`grant:${PERSON}`, "grant-1");
  return store;
}

beforeEach(() => {
  vi.stubEnv("LOOM_DELEGATION_RETURN_URL", "");
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe("Delegation.tokenFor", () => {
  it("answers a person with no grant a link for the stored verifier, warning once", async () => {
    const s = server();
    const loom = bot(s.fetch);
    const warn = vi.spyOn(loom.transport.log, "warn");
    const store = new MemoryGrantStore();
    const options: DelegationOptions = { store, returnUrl: RETURN, fetch: s.fetch };
    const d = new Delegation(loom, options);
    const first = await d.tokenFor({ person: HANDLE, clientState: "thread-7" }).catch((e: unknown) => e);
    await expect(d.tokenFor({ person: HANDLE })).rejects.toBeInstanceOf(DelegationRequired);
    expect(first).toBeInstanceOf(DelegationRequired);
    expect(first).toBeInstanceOf(AuthError);
    expect((first as DelegationRequired).consentLink).toBe(`${BASE}/oauth/delegate?state=s1`);
    const verifier = store.get(`verifier:${HANDLE}`) ?? "";
    expect(verifier.length).toBeGreaterThanOrEqual(43);
    expect(s.links[0]).toMatchObject({
      platform_user_hint: HANDLE,
      return_url: RETURN,
      client_state: "thread-7",
      code_challenge: challenge(verifier),
    });
    expect(s.links[1]?.code_challenge).toBe(s.links[0]?.code_challenge);
    expect(s.forms).toEqual([]);
    expect(warn.mock.calls.filter(([m]) => String(m).includes("process's memory"))).toHaveLength(1);
  });

  it("warns nothing with a store of the bot's own", async () => {
    const s = server();
    const loom = bot(s.fetch);
    const warn = vi.spyOn(loom.transport.log, "warn");
    const values = new Map<string, string>();
    const store: GrantStore = {
      get: async (k) => values.get(k),
      put: async (k, v) => void values.set(k, v),
      drop: async (k) => void values.delete(k),
    };
    await expect(
      new Delegation(loom, { store, returnUrl: RETURN, fetch: s.fetch }).tokenFor({ person: HANDLE }),
    ).rejects.toBeInstanceOf(DelegationRequired);
    expect(warn.mock.calls.filter(([m]) => String(m).includes("process's memory"))).toHaveLength(0);
    expect(values.has(`verifier:${HANDLE}`)).toBe(true);
  });

  it("exchanges a grant with the key proof and the link fields", async () => {
    const s = server([issued()]);
    const store = withGrant();
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    const asked: TokenForOptions = { person: PERSON, clientState: "thread-7" };
    const tok = await d.tokenFor(asked);
    expect(s.forms).toEqual([
      {
        grant_type: "urn:ietf:params:oauth:grant-type:token-exchange",
        client_id: "triage-bot",
        actor_token: "key-proof",
        actor_token_type: "urn:ietf:params:oauth:token-type:jwt",
        subject_token: "grant-1",
        subject_token_type: "urn:ietf:params:oauth:token-type:refresh_token",
        consent_code_challenge: challenge(store.get(`verifier:${PERSON}`) ?? ""),
        consent_return_url: RETURN,
        consent_client_state: "thread-7",
      },
    ]);
    expect(tok.accessToken).toBe("at1");
    expect(tok.consentExpiresAt).toBe("2027-01-20T00:00:00.000Z");
    expect(tok.renewalLink).toBe("");
  });

  it("reuses the token until a call refuses it, and one exchange serves concurrent callers", async () => {
    const s = server([issued("at1"), issued("at2")]);
    const d = new Delegation(bot(s.fetch), { store: withGrant(), returnUrl: RETURN, fetch: s.fetch });
    const [a, b] = await Promise.all([d.tokenFor({ person: PERSON }), d.tokenFor({ person: PERSON })]);
    expect(a).toBe(b);
    expect(s.forms).toHaveLength(1);
    expect((await d.tokenFor({ person: PERSON, refused: "at1" })).accessToken).toBe("at2");
    expect((await d.tokenFor({ person: PERSON, refused: "at1" })).accessToken).toBe("at2");
    expect(s.forms).toHaveLength(2);
  });

  it("keeps a re-signed grant and hides the token and the renewal link from JSON and inspect", async () => {
    const s = server([issued("at1", { refresh_token: "grant-2", renewal_link: `${BASE}/oauth/delegate?state=r` })]);
    const store = withGrant();
    const tok = await new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch }).tokenFor({
      person: PERSON,
    });
    expect(store.get(`grant:${PERSON}`)).toBe("grant-2");
    expect(tok.renewalLink).toMatch(/state=r$/);
    expect(tok.accessToken).toBe("at1");
    expect(JSON.stringify(tok)).not.toMatch(/at1|state=r/);
    expect(inspect(tok)).not.toMatch(/at1|state=r/);
    expect(inspect(tok, { showHidden: true, getters: true })).not.toMatch(/at1|state=r/);
    expect(tok).toBeInstanceOf(DelegatedToken);
  });

  it("drops the grant of a consent that no longer holds, tries the group consent once, and throws its link", async () => {
    const link = `${BASE}/oauth/delegate?state=again`;
    const s = server([requiredAnswer(link), requiredAnswer(`${BASE}/oauth/delegate?state=group`)]);
    const store = withGrant();
    const err = await new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch })
      .tokenFor({ person: PERSON })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(DelegationRequired);
    expect((err as DelegationRequired).consentLink).toMatch(/state=group$/);
    expect(s.forms.map((f) => f.subject_token_type)).toEqual([REFRESH, JWT]);
    expect(store.get(`grant:${PERSON}`)).toBeUndefined();
    // A handle that is no address gets the refused exchange's own link.
    store.put(`grant:${HANDLE}`, "grant-2");
    const t = server([requiredAnswer(link)]);
    const handle = await new Delegation(bot(t.fetch), { store, returnUrl: RETURN, fetch: t.fetch })
      .tokenFor({ person: HANDLE })
      .catch((e: unknown) => e);
    expect((handle as DelegationRequired).consentLink).toBe(link);
    expect(t.forms).toHaveLength(1);
  });

  it("keeps the grant on a plain refusal", async () => {
    const s = server([{ status: 400, body: { error: "invalid_grant", error_description: "not a grant" } }]);
    const store = withGrant();
    const err = await new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch })
      .tokenFor({ person: PERSON })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(AuthError);
    expect(err).not.toBeInstanceOf(DelegationRequired);
    expect(String(err)).toMatch(/invalid_grant not a grant/);
    expect(store.get(`grant:${PERSON}`)).toBe("grant-1");
  });

  it("reads a busy server as retryable", async () => {
    const s = server([{ status: 503, body: { error: "temporarily_unavailable" } }]);
    const err = await new Delegation(bot(s.fetch), { store: withGrant(), returnUrl: RETURN, fetch: s.fetch })
      .tokenFor({ person: PERSON })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(BackendUnavailable);
    expect((err as BackendUnavailable).retryable).toBe(true);
  });

  it("refuses with no return URL or no bot key before anything is sent", async () => {
    const s = server();
    await expect(new Delegation(bot(s.fetch), { fetch: s.fetch }).tokenFor({ person: PERSON })).rejects.toThrow(
      /LOOM_DELEGATION_RETURN_URL/,
    );
    await expect(
      new Delegation(bot(s.fetch, false), { returnUrl: RETURN, fetch: s.fetch }).tokenFor({ person: PERSON }),
    ).rejects.toThrow(/LOOM_CLIENT_KEY/);
    expect(s.forms).toEqual([]);
    expect(s.links).toEqual([]);
  });

  it("takes the return URL from the environment and hangs off the agent", async () => {
    vi.stubEnv("LOOM_DELEGATION_RETURN_URL", RETURN);
    const s = server();
    const agent = new Agent("acme", "support", "triage", bot(s.fetch));
    expect(agent.delegation).toBe(agent.delegation);
    await expect(new Delegation(agent, { fetch: s.fetch }).tokenFor({ person: HANDLE })).rejects.toBeInstanceOf(
      DelegationRequired,
    );
    expect(s.links[0]?.return_url).toBe(RETURN);
  });
});

describe("Delegation audiences", () => {
  it("asks for the audiences given and binds each token to one", async () => {
    const s = server([
      issued("at-eng", { aud_principal: "group:eng" }),
      issued("at-all", { aud_principal: "everyone" }),
    ]);
    const store = new MemoryGrantStore();
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    const link = await d.consentLink({ person: PERSON, audiences: ["group:eng", "everyone"] });
    expect(link).toBe(`${BASE}/oauth/delegate?state=s1`);
    expect(s.links[0]).toMatchObject({ platform_user_hint: PERSON, audiences: ["group:eng", "everyone"] });
    await expect(d.consentLink({ person: PERSON })).resolves.toMatch(/state=s2$/);
    expect(s.links[1]).not.toHaveProperty("audiences");

    store.put(`grant:${PERSON}`, "grant-1");
    const eng = await d.tokenFor({ person: PERSON, audience: "group:eng" });
    const all = await d.tokenFor({ person: PERSON, audience: "everyone" });
    expect(s.forms.map((f) => f.aud_principal)).toEqual(["group:eng", "everyone"]);
    expect([eng.audPrincipal, all.audPrincipal]).toEqual(["group:eng", "everyone"]);
    expect(await d.tokenFor({ person: PERSON, audience: "group:eng" })).toBe(eng);
    expect(s.forms).toHaveLength(2);
    expect(JSON.stringify(eng)).toMatch(/"audPrincipal":"group:eng"/);
  });

  it("shares one cached token among the spellings of one audience", async () => {
    const s = server([issued("at-eng", { aud_principal: "group:eng" })]);
    const d = new Delegation(bot(s.fetch), { store: withGrant(), returnUrl: RETURN, fetch: s.fetch });
    const eng = await d.tokenFor({ person: PERSON, audience: " Group:ENG " });
    expect(await d.tokenFor({ person: PERSON, audience: "group:eng" })).toBe(eng);
    expect(s.forms.map((f) => f.aud_principal)).toEqual(["group:eng"]);
  });

  it("asks a person with no grant for the token's audience", async () => {
    const s = server();
    const d = new Delegation(bot(s.fetch), { returnUrl: RETURN, fetch: s.fetch });
    await expect(d.tokenFor({ person: PERSON, audience: "group:eng" })).rejects.toBeInstanceOf(DelegationRequired);
    expect(s.links[0]?.audiences).toEqual(["group:eng"]);
    // A group consent binds no audience: no person assertion is exchanged for one asked.
    expect(s.forms).toEqual([]);
  });

  it("drops the person's token for every audience when the consent no longer holds", async () => {
    const s = server([
      issued("at-eng", { aud_principal: "group:eng" }),
      { status: 400, body: { error: "invalid_grant", reason: "delegation_required", consent_link: "l" } },
      issued("at-eng-2", { aud_principal: "group:eng" }),
    ]);
    const store = withGrant();
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    await d.tokenFor({ person: PERSON, audience: "group:eng" });
    await expect(d.tokenFor({ person: PERSON, audience: "everyone" })).rejects.toBeInstanceOf(DelegationRequired);
    store.put(`grant:${PERSON}`, "grant-2");
    expect((await d.tokenFor({ person: PERSON, audience: "group:eng" })).accessToken).toBe("at-eng-2");
    expect(s.forms).toHaveLength(3);
  });

  it("refuses a link and a token a server a release behind does not bind", async () => {
    const s = server(
      [
        issued("at-any", { refresh_token: "grant-2" }),
        issued("at-all", { aud_principal: "everyone" }),
        issued("at-eng", { aud_principal: "group:eng" }),
      ],
      true,
    );
    const store = withGrant();
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    const link = d.consentLink({ person: PERSON, audiences: ["group:eng"] });
    await expect(link).rejects.toMatchObject({ name: "NotAppliedError", fields: ["audiences"] });
    await expect(d.consentLink({ person: PERSON })).resolves.toMatch(/state=s2$/);

    for (const bound of ["no audience", "everyone"]) {
      const token = d.tokenFor({ person: PERSON, audience: "group:eng" });
      await expect(token).rejects.toBeInstanceOf(NotAppliedError);
      await expect(token).rejects.toThrow(`bound to ${bound}, not group:eng`);
    }
    // The re-signed grant is kept; neither unbound token is: the next call exchanges again.
    expect(store.get(`grant:${PERSON}`)).toBe("grant-2");
    const eng = await d.tokenFor({ person: PERSON, audience: " Group:ENG " });
    expect([eng.accessToken, eng.audPrincipal]).toEqual(["at-eng", "group:eng"]);
    expect(s.forms).toHaveLength(3);
  });

  it("asks for the audience asked when a lapsed consent's refusal carries no link", async () => {
    const s = server([requiredAnswer()]);
    const store = withGrant();
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    const err = await d
      .tokenFor({ person: PERSON, audience: " Group:ENG ", clientState: "t-1" })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(DelegationRequired);
    expect((err as DelegationRequired).consentLink).toBe(`${BASE}/oauth/delegate?state=s1`);
    expect(s.links[0]).toMatchObject({ audiences: ["group:eng"], client_state: "t-1" });
    expect(s.forms.map((f) => f.subject_token_type)).toEqual([REFRESH]);
    expect(store.get(`grant:${PERSON}`)).toBeUndefined();
  });

  it("binds the first token of a redeemed code to the audience given", async () => {
    const s = server([issued("at1", { refresh_token: "grant-1", aud_principal: "everyone" })]);
    const store = new MemoryGrantStore();
    store.put(`verifier:${PERSON}`, "v".repeat(64));
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    await d.redeem({ code: "code-1", person: PERSON, audience: "everyone" });
    expect(s.forms[0]?.aud_principal).toBe("everyone");
    expect((await d.tokenFor({ person: PERSON, audience: "everyone" })).accessToken).toBe("at1");
    expect(s.forms).toHaveLength(1);
  });
});

describe("Delegation.tokenFor under an org admin's group consent", () => {
  it("exchanges a person assertion for an address with no grant, and keeps no grant", async () => {
    const s = server([issued("member-1")]);
    const store = new MemoryGrantStore();
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    const tok = await d.tokenFor({ person: PERSON, clientState: "thread-7" });
    expect(s.forms).toEqual([
      {
        grant_type: "urn:ietf:params:oauth:grant-type:token-exchange",
        client_id: "triage-bot",
        actor_token: "key-proof",
        actor_token_type: JWT,
        subject_token: `person-proof:${PERSON}`,
        subject_token_type: JWT,
        consent_code_challenge: challenge(store.get(`verifier:${PERSON}`) ?? ""),
        consent_return_url: RETURN,
        consent_client_state: "thread-7",
      },
    ]);
    expect(tok.accessToken).toBe("member-1");
    expect(store.get(`grant:${PERSON}`)).toBeUndefined();
    expect(await d.tokenFor({ person: PERSON })).toBe(tok);
    expect(s.links).toEqual([]);
  });

  it("reads the shared token-route refusal vector as DelegationRequired with its link", async () => {
    const vectors: { vectors: Array<{ kind: string } & Answer & { expect: { consent_link: string } }> } = JSON.parse(
      readFileSync(new URL("../../testdata/refusal_vectors.json", import.meta.url), "utf8"),
    );
    for (const vector of vectors.vectors.filter((v) => v.kind === "oauth")) {
      const s = server([{ status: vector.status, body: vector.body }]);
      const err = await new Delegation(bot(s.fetch), { returnUrl: RETURN, fetch: s.fetch })
        .tokenFor({ person: PERSON })
        .catch((e: unknown) => e);
      expect(err).toBeInstanceOf(DelegationRequired);
      expect((err as DelegationRequired).consentLink).toBe(vector.expect.consent_link);
      expect((err as DelegationRequired).message).not.toContain(vector.expect.consent_link);
      expect(s.links).toEqual([]);
    }
  });

  it("throws the exchange's own link when no group consent holds the person, asking for no other", async () => {
    const link = `${BASE}/oauth/delegate?state=signed`;
    const s = server([requiredAnswer(link)]);
    const err = await new Delegation(bot(s.fetch), { returnUrl: RETURN, fetch: s.fetch })
      .tokenFor({ person: PERSON })
      .catch((e: unknown) => e);
    expect((err as DelegationRequired).consentLink).toBe(link);
    expect(s.links).toEqual([]);
  });

  it("serves a person whose own grant was dropped through the group consent, with one assertion", async () => {
    const s = server([requiredAnswer(`${BASE}/oauth/delegate?state=again`), issued("member-1")]);
    const store = withGrant();
    const tok = await new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch }).tokenFor({
      person: PERSON,
    });
    expect(tok.accessToken).toBe("member-1");
    expect(s.forms.map((f) => f.subject_token_type)).toEqual([REFRESH, JWT]);
    expect(s.forms[1]?.subject_token).toBe(`person-proof:${PERSON}`);
    expect(store.get(`grant:${PERSON}`)).toBeUndefined();
    expect(s.links).toEqual([]);
  });

  it("takes the person's own grant first once a redemption stored it", async () => {
    const s = server([issued("at1", { refresh_token: "grant-1", expires_in: 10 }), issued("at2")]);
    const store = new MemoryGrantStore();
    store.put(`verifier:${PERSON}`, "v".repeat(64));
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    await d.redeem({ code: "code-1", person: PERSON });
    expect((await d.tokenFor({ person: PERSON })).accessToken).toBe("at2");
    expect(s.forms[1]).toMatchObject({ subject_token: "grant-1", subject_token_type: REFRESH });
  });

  it("falls back to the consent link on a server that takes only a grant, or for a handle", async () => {
    const s = server([{ status: 400, body: { error: "invalid_request", error_description: "send a refresh_token" } }]);
    const d = new Delegation(bot(s.fetch), { returnUrl: RETURN, fetch: s.fetch });
    const err = await d.tokenFor({ person: PERSON }).catch((e: unknown) => e);
    expect((err as DelegationRequired).consentLink).toBe(`${BASE}/oauth/delegate?state=s1`);
    await expect(d.tokenFor({ person: HANDLE })).rejects.toBeInstanceOf(DelegationRequired);
    await expect(d.tokenFor({ person: "ada@team@example.com" })).rejects.toBeInstanceOf(DelegationRequired);
    expect(s.forms).toHaveLength(1);
    expect(s.links.map((l) => l.platform_user_hint)).toEqual([PERSON, HANDLE, "ada@team@example.com"]);
  });

  it("reads a fleet not ready for group tokens as retryable", async () => {
    const s = server([{ status: 503, body: { error: "temporarily_unavailable" } }]);
    const err = await new Delegation(bot(s.fetch), { returnUrl: RETURN, fetch: s.fetch })
      .tokenFor({ person: PERSON })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(BackendUnavailable);
    expect(s.links).toEqual([]);
  });

  it("stays the one call", () => {
    expect("tokenForMember" in Delegation.prototype).toBe(false);
  });
});

describe("Delegation.redeem", () => {
  it("stores the grant and spends the verifier", async () => {
    const s = server([issued("at1", { refresh_token: "grant-1" })]);
    const store = new MemoryGrantStore();
    store.put(`verifier:${PERSON}`, "v".repeat(64));
    const d = new Delegation(bot(s.fetch), { store, returnUrl: RETURN, fetch: s.fetch });
    await d.redeem({ code: "code-1", person: PERSON });
    expect(s.forms).toEqual([
      {
        grant_type: "authorization_code",
        code: "code-1",
        redirect_uri: RETURN,
        code_verifier: "v".repeat(64),
        client_id: "triage-bot",
        client_assertion_type: "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        client_assertion: "key-proof",
      },
    ]);
    expect(store.get(`grant:${PERSON}`)).toBe("grant-1");
    expect(store.get(`verifier:${PERSON}`)).toBeUndefined();
    expect((await d.tokenFor({ person: PERSON })).accessToken).toBe("at1");
    expect(s.forms).toHaveLength(1);
  });

  it("sends nothing with no pending link", async () => {
    const s = server();
    await expect(
      new Delegation(bot(s.fetch), { returnUrl: RETURN, fetch: s.fetch }).redeem({ code: "c", person: PERSON }),
    ).rejects.toThrow(/shared GrantStore/);
    expect(s.forms).toEqual([]);
  });
});

describe("MachineLogin.clientAssertion", () => {
  it("refuses a bot with no key", async () => {
    const login = new MachineLogin({ baseUrl: BASE, clientId: "ci-bot", fetch: server().fetch });
    expect(login.hasKey).toBe(false);
    await expect(login.clientAssertion()).rejects.toThrow(/needs the bot's key/);
  });
});
