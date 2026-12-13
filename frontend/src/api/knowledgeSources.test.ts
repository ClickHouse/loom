import { afterEach, describe, expect, it, vi } from "vitest";
import { syncKnowledgeSourceNow } from "./knowledgeSources";

const SCOPE = { org: "acme", namespace: "docs" };

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the sync request client", () => {
  // Fails when an acceptance is sent without the full listing it needs or under a name the
  // server does not read, or when a plain request carries the key and accepts a loss
  // nobody confirmed.
  it("accepting sends full and accept_absent, and a plain request names no accept_absent", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    await syncKnowledgeSourceNow(SCOPE, "notes", false);
    await syncKnowledgeSourceNow(SCOPE, "notes", true);
    await syncKnowledgeSourceNow(SCOPE, "notes", true, true);
    // An acceptance always lists every document, whatever `full` says.
    await syncKnowledgeSourceNow(SCOPE, "notes", false, true);
    expect(
      fetchMock.mock.calls.map(([url, init]) => {
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        return [url.split("/v1/")[1], body];
      }),
    ).toEqual([
      ["knowledge.source.sync_now", { ...SCOPE, name: "notes", full: false }],
      ["knowledge.source.sync_now", { ...SCOPE, name: "notes", full: true }],
      ["knowledge.source.sync_now", { ...SCOPE, name: "notes", full: true, accept_absent: true }],
      ["knowledge.source.sync_now", { ...SCOPE, name: "notes", full: true, accept_absent: true }],
    ]);
  });
});
