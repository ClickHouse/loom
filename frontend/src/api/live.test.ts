import { afterEach, describe, expect, it, vi } from "vitest";
import { LONG_CALL_MS } from "../api";
import {
  addLiveSource,
  approveLiveSpec,
  checkLiveSource,
  listLiveSources,
  LIVE_SOURCES_MAX,
  removeLiveSource,
  rotateLiveSource,
  setLiveSpec,
} from "./live";

const SCOPE = { org: "acme", namespace: "docs" };

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function stubFetch() {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ sources: [] }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const sent = (init: RequestInit | undefined) => {
  const { consumer: _every, ...body } = JSON.parse(String(init?.body));
  return body;
};

describe("the live source client", () => {
  // Fails when a call that runs the checklist, the golden check or an inline card
  // retirement takes the 60 s default, which gives up while the server goes on.
  it("gives the long calls the long bound and the others the default", async () => {
    stubFetch();
    const timeout = vi.spyOn(AbortSignal, "timeout");
    const bounds = async (call: () => Promise<unknown>) => {
      timeout.mockClear();
      await call();
      return timeout.mock.calls.map(([ms]) => ms);
    };
    const long = [
      () => addLiveSource({ ...SCOPE, name: "events", credential: "x" }),
      () => rotateLiveSource({ ...SCOPE, name: "events", credential: "x" }),
      () => checkLiveSource(SCOPE, "events"),
      () => approveLiveSpec(SCOPE, "events", "a".repeat(64)),
      () => removeLiveSource(SCOPE, "events", true),
    ];
    for (const call of long) expect(await bounds(call)).toEqual([LONG_CALL_MS]);
    for (const call of [
      () => listLiveSources(SCOPE),
      () => setLiveSpec(SCOPE, "events", {}),
      () => removeLiveSource(SCOPE, "events", false),
    ])
      expect(await bounds(call)).not.toContain(LONG_CALL_MS);
  });

  // Fails when a caller's own signal replaces the long bound instead of joining it.
  it("lets a caller's signal cancel a long call", async () => {
    const fetchMock = stubFetch();
    const ctl = new AbortController();
    await checkLiveSource(SCOPE, "events", { signal: ctl.signal });
    const signal = fetchMock.mock.calls[0][1]?.signal;
    expect(signal?.aborted).toBe(false);
    ctl.abort();
    expect(signal?.aborted).toBe(true);
  });

  // Fails when the list asks for the op's default page, which drops a namespace's sources
  // past the 50th.
  it("asks for the list's most rows", async () => {
    const fetchMock = stubFetch();
    await listLiveSources(SCOPE);
    const [[url, init]] = fetchMock.mock.calls;
    expect([url.split("/v1/")[1], sent(init)]).toEqual(["live.source.list", { ...SCOPE, limit: LIVE_SOURCES_MAX }]);
    expect(LIVE_SOURCES_MAX).toBe(1000);
  });

  // Fails when a caller's projection is dropped, so the server reads every column's data.
  it("sends the columns a caller asks for", async () => {
    const fetchMock = stubFetch();
    await listLiveSources(SCOPE, { fields: ["name", "breaker"] });
    const [[, init]] = fetchMock.mock.calls;
    expect(sent(init)).toEqual({ ...SCOPE, limit: LIVE_SOURCES_MAX, fields: ["name", "breaker"] });
  });

  // Fails when a replica on an older build, which refuses a column it does not serve by
  // name, fails the whole read during a rolling upgrade instead of answering it without
  // that column.
  it("reads the list again with every column when a replica refuses a column's name", async () => {
    const fetchMock = stubFetch();
    const refused = {
      code: "VALIDATION_FAILED",
      message: "fields: unknown output field(s) ['breaker']",
      unknown_fields: ["breaker"],
      known_fields: ["engine", "name"],
    };
    fetchMock.mockResolvedValueOnce(Response.json({ detail: refused }, { status: 422 }));
    expect(await listLiveSources(SCOPE, { fields: ["name", "breaker"] })).toEqual({ sources: [] });
    expect(fetchMock.mock.calls.map(([, init]) => sent(init))).toEqual([
      { ...SCOPE, limit: LIVE_SOURCES_MAX, fields: ["name", "breaker"] },
      { ...SCOPE, limit: LIVE_SOURCES_MAX },
    ]);
  });

  // Fails when another refusal is sent again, hiding a real fault behind a second read.
  it("answers any other refusal of a projected list as it is", async () => {
    const fetchMock = stubFetch();
    const refused = { code: "VALIDATION_FAILED", message: "limit: at most 1000" };
    fetchMock.mockResolvedValueOnce(Response.json({ detail: refused }, { status: 422 }));
    await expect(listLiveSources(SCOPE, { fields: ["name"] })).rejects.toMatchObject({ status: 422 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  // Fails when approve sends anything but the whole digest it was given, or remove its
  // apply flag.
  it("sends the digest and the apply flag as given", async () => {
    const fetchMock = stubFetch();
    const digest = "0123456789abcdef".repeat(4);
    await approveLiveSpec(SCOPE, "events", digest);
    await removeLiveSource(SCOPE, "events", false);
    const bodies = fetchMock.mock.calls.map(([url, init]) => [url.split("/v1/")[1], sent(init)]);
    expect(bodies).toEqual([
      ["live.source.approve", { ...SCOPE, name: "events", digest }],
      ["live.source.remove", { ...SCOPE, name: "events", apply: false }],
    ]);
  });
});
