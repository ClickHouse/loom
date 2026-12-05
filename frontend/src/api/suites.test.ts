import { afterEach, describe, expect, it, vi } from "vitest";
import { getSuite, listSuites, publishSuite, retireSuite, type SuiteCase } from "./suites";

// The requests the Regression suites page makes: what each sends, and that retiring
// publishes the cases it was handed with nothing covered.

function stubFetch(body: unknown) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body)));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sent(fetchMock: ReturnType<typeof stubFetch>): { url: string; body: Record<string, unknown> } {
  const [url, init] = fetchMock.mock.calls[0];
  return { url: String(url), body: JSON.parse(String(init?.body)) as Record<string, unknown> };
}

const ID = { org: "acme", namespace: "team" };

const CASES: SuiteCase[] = [
  {
    case_id: "refund-window",
    kind: "expect",
    prompt: "How long does a customer have to ask for a refund?",
    expectation: "Thirty days from delivery.",
    withdrawn: "",
    origin: [{ namespace: "team", run_id: "run-1" }],
  },
];

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the regression suites client", () => {
  // Fails if the list read names anything but the namespace shown.
  it("lists the suites of the namespace shown", async () => {
    const fetchMock = stubFetch({ suites: [] });
    expect(await listSuites(ID)).toEqual({ suites: [] });
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/knowledge\.suites\.list$/);
    expect(body).toMatchObject(ID);
  });

  // Fails if the read asks for a past revision: the page shows the current one.
  it("reads a suite's current revision by name", async () => {
    const fetchMock = stubFetch({ found: false, revision: 0 });
    await getSuite(ID, "finance");
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/knowledge\.suites\.get$/);
    expect(body).toMatchObject({ ...ID, suite: "finance" });
    expect(body).not.toHaveProperty("revision");
  });

  // Fails if a publish sends part of the document, or leaves out the revision the
  // document was made from: the server could not refuse a suite that moved.
  it("publishes the whole document on the revision it was made from", async () => {
    const fetchMock = stubFetch({ written: true, conflict: false, revision: 1 });
    const document = { memory_keys: ["billing/refund-window"], memory_key_prefixes: ["billing/plans/"], cases: CASES };
    expect(await publishSuite(ID, "finance", 0, document)).toEqual({ written: true, conflict: false, revision: 1 });
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/knowledge\.suites\.publish$/);
    expect(body).toMatchObject({ ...ID, suite: "finance", expected_revision: 0, ...document });
  });

  // Fails if retiring keeps a key or a prefix, drops or rewrites a case, or publishes
  // without the revision the caller was shown.
  it("retires a suite by publishing its cases with nothing covered, on the revision shown", async () => {
    const fetchMock = stubFetch({ written: true, conflict: false, revision: 4 });
    expect(await retireSuite(ID, "finance", 3, CASES)).toEqual({
      written: true,
      conflict: false,
      revision: 4,
    });
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/knowledge\.suites\.publish$/);
    expect(body).toMatchObject({
      ...ID,
      suite: "finance",
      expected_revision: 3,
      memory_keys: [],
      memory_key_prefixes: [],
      cases: CASES,
    });
  });
});
