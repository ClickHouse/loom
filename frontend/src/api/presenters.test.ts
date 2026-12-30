import { afterEach, describe, expect, it, vi } from "vitest";
import { clearToken, setPageOwner, setToken } from "../api";
import { NotAppliedError } from "../lib/notApplied";
import { listPresentable, setPresenting } from "./presenters";

afterEach(() => {
  clearToken();
  setPageOwner(null);
  vi.unstubAllGlobals();
});

function answering(body: unknown) {
  const fetch = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body)));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("presenter API", () => {
  it("lists presentable sources with the notice, and presents under the version it names", async () => {
    await setToken("personal-test-bearer");
    const row = {
      id: "5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e",
      name: "team-wiki",
      kind: "notion",
      namespace: "support",
      presenter_state: "",
      notice_version: 1,
    };
    const fetch = answering({ sources: [], presentable: [row], presenter_notice: "Read this first." });
    expect(await listPresentable("acme", "support")).toEqual({ presentable: [row], notice: "Read this first." });
    await setPresenting("acme", row.id, true, 1);
    await setPresenting("acme", row.id, false, 1);
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      "/v1/knowledge.source.list",
      "/v1/knowledge.source.presenter_set",
      "/v1/knowledge.source.presenter_set",
    ]);
    const bodies = fetch.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies[0]).toMatchObject({ org: "acme", namespace: "support", presentable: true });
    expect(bodies[1]).toMatchObject({ org: "acme", source_id: row.id, present: true, notice_version: 1 });
    // A stop sends no notice version: the server reads none.
    expect(bodies[2]).toMatchObject({ org: "acme", source_id: row.id, present: false });
    expect(bodies[2]).not.toHaveProperty("notice_version");
  });

  it("refuses a server that ignores presentable rather than listing its namespace's sources", async () => {
    await setToken("personal-test-bearer");
    answering({ sources: [{ name: "team-wiki" }], ignored_args: ["presentable"] });
    await expect(listPresentable("acme", "support")).rejects.toBeInstanceOf(NotAppliedError);
  });
});
