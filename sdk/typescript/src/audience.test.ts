import { afterEach, describe, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
import {
  askerNote,
  chooseAudience,
  MAX_MEMBERSHIP_CACHE_S,
  MembershipCheck,
  WITHHELD_FOR_AUDIENCE,
} from "./audience.js";
import { AuthError, NotAppliedError } from "./errors.js";

const GROUP = "group:eng";

type Answer = (path: string, body: Record<string, unknown>, audience: string | undefined) => unknown;

// An Agent whose every request is answered by `answer`; each request's path, body and audience.
function agent(answer: Answer, opts: { audience?: string; membershipCacheS?: number; status?: number } = {}) {
  const sent: Array<{ path: string; body: Record<string, unknown>; audience: string | undefined }> = [];
  const fetch = async (url: string, init: RequestInit) => {
    const path = new URL(url).pathname;
    const body = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
    const audience = (init.headers as Record<string, string>)["X-Loom-Audience"];
    sent.push({ path, body, audience });
    return new Response(JSON.stringify(answer(path, body, audience)), { status: opts.status ?? 200 });
  };
  const a = new Agent(
    "acme",
    "docs",
    "bot",
    { baseUrl: "http://loom.test", apiKey: "k", fetch, retry: { maxAttempts: 1 }, audience: opts.audience ?? "" },
    { membershipCacheS: opts.membershipCacheS },
  );
  return { a, sent };
}

const echo: Answer = (_path, _body, audience) => ({ results: [], audience });

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("chooseAudience", () => {
  it.each([
    [null, true, "everyone", "everyone"],
    [true, true, "everyone", "everyone"],
    [true, false, "everyone", GROUP],
    [false, false, "everyone", "everyone"],
    [null, false, "everyone", "everyone"],
    [false, false, null, null],
    [null, true, null, null],
  ] as const)("members %s, public %s, open %s: %s", (membersOk, conversationPublic, openPrincipal, chosen) => {
    expect(chooseAudience({ group: GROUP, membersOk, openPrincipal, conversationPublic })).toBe(chosen);
  });
});

describe("askerNote", () => {
  it("is the one sentence a chat app shows", () => {
    expect(WITHHELD_FOR_AUDIENCE).toBe(
      "Some sources you can read were left out because not everyone here can read them. " +
        "Ask me in a direct message to include them.",
    );
  });

  it.each([
    [{ withheld: { audience: 3 } }, true],
    [{ withheld: { label: 1, audience: 0 } }, true],
    [{ withheld: {}, legs: [{ leg: "knowledge", state: "skipped", reason: "audience" }] }, true],
    [{ legs: [{ leg: "memory", state: "partial", reason: "audience" }] }, true],
    [{ withheld: { stale_copy: 2 }, legs: [{ leg: "memory", state: "searched" }] }, false],
    [{ legs: [{ leg: "live", state: "skipped", reason: "not_connected" }] }, false],
    [null, false],
  ])("coverage %j: %s", (coverage, noted) => {
    expect(askerNote({ results: [], coverage })).toBe(noted ? WITHHELD_FOR_AUDIENCE : null);
  });

  it("is the agent's coverage note", () => {
    expect(agent(echo).a.coverage.askerNote({ coverage: { withheld: { audience: 1 } } })).toBe(WITHHELD_FOR_AUDIENCE);
  });
});

describe("withAudience", () => {
  it("names the audience on every call of its block and requires the echo", async () => {
    const { a, sent } = agent(echo, { audience: "everyone" });
    await a.withAudience(GROUP, async (scoped) => {
      await scoped.recall("q");
      await scoped.contextPack({ query: "q" } as never);
      await scoped.withAudience("public", (inner) => inner.recall("q"));
      await scoped.call("memory.search", { query: "q" } as never, {}, { audience: "user:ada" });
    });
    await a.recall("q");
    expect(sent.map((s) => s.audience)).toEqual([GROUP, GROUP, "public", "user:ada", "everyone"]);

    const bare = agent(() => ({ results: [] }));
    const err = await bare.a
      .withAudience(GROUP, (scoped) => scoped.contextPack({ query: "q" } as never))
      .catch((e) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect((err as NotAppliedError).fields).toEqual(["audience"]);
  });

  it("names it on the calls of the sessions, tools and publications the scoped Agent makes", async () => {
    const published = { outcome: "published", doc_id: "d-guide/a", revision: 1 };
    const { a, sent } = agent((path, body, audience) =>
      path === "/v1/knowledge.add" ? { ...published, audience } : echo(path, body, audience),
    );
    await a.withAudience(GROUP, async (scoped) => {
      await scoped.session("t", { flushEvery: 0 }).resume({ history: 0 });
      const tools = scoped.tools(
        { userId: "u1" },
        { only: ["loom_update", "loom_code_lookup"], codeNamespace: "code-repo" },
      );
      await tools.execute("loom_update", { memory_key: "k", value: "v" });
      await tools.execute("loom_code_lookup", { kind: "symbol", target: "pkg.fn" });
      await scoped.publication("p1").add("guide/a", "alpha");
    });
    await a.tools({}, { only: ["loom_code_lookup"], codeNamespace: "code-repo" }).execute("loom_code_lookup", {
      kind: "symbol",
      target: "pkg.fn",
    });
    expect(sent.map((s) => [s.path, s.audience])).toEqual([
      ["/v1/context.pack", GROUP],
      ["/v1/memory.update", GROUP],
      ["/v1/code.symbol", GROUP],
      ["/v1/knowledge.add", GROUP],
      ["/v1/code.symbol", undefined],
    ]);
  });

  it("starts one mentor brief however many scoped Agents make calls", async () => {
    vi.stubEnv("LOOM_MENTOR_BRIEF", "on");
    const { a, sent } = agent(echo);
    for (let i = 0; i < 3; i++) await a.withAudience(GROUP, (scoped) => scoped.recall("q"));
    await a.recall("q");
    // The background brief is on its way to fetch: give it its turns.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(sent.filter((s) => s.path === "/v1/mentor.brief")).toHaveLength(1);
  });

  it("shares the delegation of the Agent it came from, nested too", async () => {
    const { a } = agent(echo);
    const scoped = await a.withAudience(GROUP, (s) => s.withAudience("everyone", (inner) => inner.delegation));
    expect(scoped).toBe(a.delegation);
  });

  it.each(["", "  ", "group:a\nX: y", null])("refuses the audience %j", async (bad) => {
    await expect(agent(echo).a.withAudience(bad as string, () => undefined)).rejects.toThrow(TypeError);
  });
});

describe("checkMembers", () => {
  const members: Answer = (_path, body) => ({
    all_members: !(body.persons as string[]).includes("eve@example.com"),
    unresolved: 0,
  });

  it("is kept for the exact member set", async () => {
    const { a, sent } = agent(members);
    const persons = ["ada@example.com", "eve@example.com"];
    expect(await a.audience.checkMembers(GROUP, persons)).toBe(false);
    expect(await a.audience.checkMembers(GROUP, [...persons].reverse())).toBe(false);
    expect(sent).toHaveLength(1);
    expect(await a.audience.checkMembers(GROUP, ["ada@example.com"])).toBe(true);
    expect(sent).toHaveLength(2);
    expect(sent[0]?.path).toBe("/v1/identity.members_in");
    expect([sent[0]?.body.org, sent[0]?.body.group, sent[0]?.body.persons]).toEqual(["acme", GROUP, persons]);
  });

  it("throws a refusal and never keeps it", async () => {
    const refusal = () => ({
      code: "AUTH_INSUFFICIENT",
      message: "this caller may not check membership of that group",
      reason: "group_not_registered",
    });
    const { a, sent } = agent(refusal, { status: 403 });
    for (let i = 0; i < 2; i++)
      await expect(a.audience.checkMembers(GROUP, ["ada@example.com"])).rejects.toThrow(AuthError);
    expect(sent).toHaveLength(2);
  });

  it("asks every time with no cache, and the cache time is bounded", async () => {
    const { a, sent } = agent(members, { membershipCacheS: 0 });
    await a.audience.checkMembers(GROUP, ["ada@example.com"]);
    await a.audience.checkMembers(GROUP, ["ada@example.com"]);
    expect(sent).toHaveLength(2);
    expect(() => new MembershipCheck(a, { membershipCacheS: MAX_MEMBERSHIP_CACHE_S + 1 })).toThrow(RangeError);
    expect(() => new MembershipCheck(a, { membershipCacheS: -1 })).toThrow(RangeError);
  });

  it("ages an answer on the monotonic clock: a wall clock stepped back keeps it no longer", async () => {
    const { a, sent } = agent(members, { membershipCacheS: 60 });
    let elapsed = 0;
    const real = performance.now.bind(performance);
    vi.spyOn(performance, "now").mockImplementation(() => real() + elapsed);
    const wall = Date.now();
    try {
      await a.audience.checkMembers(GROUP, ["ada@example.com"]);
      elapsed += 61_000;
      vi.spyOn(Date, "now").mockReturnValue(wall - 3_600_000);
      await a.audience.checkMembers(GROUP, ["ada@example.com"]);
    } finally {
      vi.restoreAllMocks();
    }
    expect(sent).toHaveLength(2);
  });

  it("is shared with the scoped Agent", async () => {
    const { a, sent } = agent(members);
    await a.audience.checkMembers(GROUP, ["ada@example.com"]);
    await a.withAudience(GROUP, (scoped) => scoped.audience.checkMembers(GROUP, ["ada@example.com"]));
    expect(sent).toHaveLength(1);
  });
});
