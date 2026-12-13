import { afterEach, describe, expect, it, vi } from "vitest";
import { AGENT_USE_DEFAULT_DAYS, codeAgentUse } from "./agentUse";

// What the adoption report client sends.

function stubFetch(body: unknown) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body)));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

// The request's path and body, without the `consumer` every dashboard call carries.
function sent(fetchMock: ReturnType<typeof stubFetch>): { url: string; body: Record<string, unknown> } {
  const [url, init] = fetchMock.mock.calls[0];
  const { consumer: _, ...body } = JSON.parse(String(init?.body)) as Record<string, unknown>;
  return { url: String(url), body };
}

const REPORT = {
  summary: "acme/api, 28 days: no reads or searches checked by a code hook; 0 direct code calls.",
  scope: "repository",
  since: "2026-11-15",
  first_event: null,
  rows: [],
  totals: [],
  top_paths: [],
  sessions_visible: "own",
  empty_reason: "no_hook_events",
  notes: [],
  method: "Est. tokens saved (net): ...",
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the adoption report client", () => {
  // Fails if a field is left out: the server reads a missing branch or client as every
  // branch or client, but a missing since_days would not be the tab's default window.
  it("asks for one repository over the default window", async () => {
    const fetchMock = stubFetch(REPORT);
    expect(await codeAgentUse({ org: "acme", namespace: "code-api" })).toEqual(REPORT);
    expect(sent(fetchMock)).toEqual({
      url: expect.stringMatching(/\/v1\/code\.agent_use$/),
      body: { org: "acme", namespace: "code-api", branch: "", since_days: AGENT_USE_DEFAULT_DAYS, client: "" },
    });
  });

  // Fails if a filter is dropped: the report would cover every branch and client.
  it("sends a branch, a window and a client", async () => {
    const fetchMock = stubFetch(REPORT);
    await codeAgentUse({ org: "acme", namespace: "code-api", branch: "code-api-rel", since_days: 7, client: "codex" });
    expect(sent(fetchMock).body).toEqual({
      org: "acme",
      namespace: "code-api",
      branch: "code-api-rel",
      since_days: 7,
      client: "codex",
    });
  });
});
