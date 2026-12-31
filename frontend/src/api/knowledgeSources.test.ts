import { afterEach, describe, expect, it, vi } from "vitest";
import {
  approveWorkerProfile,
  enrollWorkerAccount,
  excludeFromSource,
  linkWorkerSource,
  listWorkerProfiles,
  setSourceRules,
  syncKnowledgeSourceNow,
  unlinkWorkerSource,
} from "./knowledgeSources";

const SCOPE = { org: "acme", namespace: "docs" };
const WORKER = "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10";
const DIGEST = "a1".repeat(32);
// A connection of a member's own account, which is no worker's id.
const CONNECTION = "0d2e4f6a-8b1c-4d3e-9f5a-7b6c5d4e3f2a";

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

  // Fails when a retry request carries `full`, which the server refuses beside `retry`.
  it("a retry request sends its classes and no full", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    await syncKnowledgeSourceNow(SCOPE, "notes", false, false, ["dependency"]);
    await syncKnowledgeSourceNow(SCOPE, "notes", false, false, []);
    const { consumer: _every, ...body } = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body).toEqual({ ...SCOPE, name: "notes", retry: ["dependency"] });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toMatchObject({ full: false });
  });
});

describe("the exclusion client", () => {
  // Fails when an exclusion is sent under `remove` or a document is let back in under
  // `add`, when either list is left out of the body, or when the call names another op.
  it("excluding sends the address in add and an empty remove, and letting back in the reverse", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ name: "notes", excluded: 1, retired: [] }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await excludeFromSource(SCOPE, "notes", { add: ["drive/a.md"] });
    await excludeFromSource(SCOPE, "notes", { remove: ["drive/a.md"] });
    expect(
      fetchMock.mock.calls.map(([url, init]) => {
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        return [url.split("/v1/")[1], body];
      }),
    ).toEqual([
      ["knowledge.source.exclude", { ...SCOPE, name: "notes", add: ["drive/a.md"], remove: [] }],
      ["knowledge.source.exclude", { ...SCOPE, name: "notes", add: [], remove: ["drive/a.md"] }],
    ]);
  });
});

describe("the worker profile approval client", () => {
  // Fails when the worker's id and the profile's digest change places, when a mode or
  // team reads is sent that was not handed in, when team reads handed in are not sent,
  // when a call is posted twice or to another op, or when the generation goes through a
  // number, which reads the largest one as 9223372036854776000.
  it("an approval posts the profile's ids, the modes, team reads and the generation as its text, once", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ status: "ok", approval_generation: "9223372036854775808" }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await approveWorkerProfile("org-a", "a", {
      workerId: WORKER,
      profileDigest: DIGEST,
      modes: ["live", "snapshot"],
      teamAccess: false,
      expectedGeneration: "9223372036854775807",
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url.split("/v1/")[1]).toBe("knowledge.source.worker_approve");
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    expect(body).toEqual({
      org: "org-a",
      namespace: "a",
      worker_id: WORKER,
      profile_digest: DIGEST,
      modes: ["live", "snapshot"],
      team_access: false,
      expected_generation: "9223372036854775807",
    });
    // The digits as they were read, in quotes: a JSON number would lose the last ones.
    expect(String(init?.body)).toContain('"expected_generation":"9223372036854775807"');
    // Team reads as they were handed in: the first approval sent none, this one sends them.
    await approveWorkerProfile("org-a", "b", {
      workerId: WORKER,
      profileDigest: DIGEST,
      modes: ["live"],
      teamAccess: true,
      expectedGeneration: "3",
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const { consumer: _each, ...teamed } = JSON.parse(String(fetchMock.mock.calls[1][1]?.body));
    expect(teamed).toEqual({
      org: "org-a",
      namespace: "b",
      worker_id: WORKER,
      profile_digest: DIGEST,
      modes: ["live"],
      team_access: true,
      expected_generation: "3",
    });
  });

  // Fails when a first page names a cursor, when a later page is asked for without the
  // cursor the page before it answered, when a page is asked for in another size than
  // the one handed in, or when the list is posted to another op.
  it("the profile list posts its page size, and after only when a cursor is given", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ status: "ok", profiles: [], next_page: null }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const after = { worker_id: WORKER, profile_digest: DIGEST };
    await listWorkerProfiles("org-a", "a", { limit: 20 });
    await listWorkerProfiles("org-a", "a", { limit: 20, after: null });
    await listWorkerProfiles("org-a", "b", { limit: 5, after });
    expect(
      fetchMock.mock.calls.map(([url, init]) => {
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        return [url.split("/v1/")[1], body];
      }),
    ).toEqual([
      ["knowledge.source.worker_profiles", { org: "org-a", namespace: "a", limit: 20 }],
      ["knowledge.source.worker_profiles", { org: "org-a", namespace: "a", limit: 20 }],
      ["knowledge.source.worker_profiles", { org: "org-a", namespace: "b", limit: 5, after }],
    ]);
  });
});

describe("the worker enrollment and link client", () => {
  // Fails when a call is posted to another op or under another key, when the worker's id
  // and the connection's change places, when the generation leaves as a number, when the
  // caller's own unlink carries a reader, or when an empty reader is left out, which the
  // server would read as the caller's own unlink.
  it("an enrollment, a link and an unlink each post their op, and a reader whenever one is given", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ status: "ok" }));
    vi.stubGlobal("fetch", fetchMock);
    const generation = "9223372036854775807";
    const ids = { workerId: WORKER, profileDigest: DIGEST, connectionId: CONNECTION, connectionGeneration: generation };
    await enrollWorkerAccount("org-a", "docs", ids);
    await linkWorkerSource("org-a", "docs", "wiki", CONNECTION);
    await unlinkWorkerSource("org-a", "docs", "wiki");
    await unlinkWorkerSource("org-a", "docs", "wiki", "ci@git.example");
    await unlinkWorkerSource("org-a", "docs", "wiki", "");
    const place = { org: "org-a", namespace: "docs" };
    const account = { worker_id: WORKER, profile_digest: DIGEST, connection_id: CONNECTION };
    expect(
      fetchMock.mock.calls.map(([url, init]) => {
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        return [url.split("/v1/")[1], body];
      }),
    ).toEqual([
      ["knowledge.source.worker_enroll", { ...place, ...account, connection_generation: generation }],
      ["knowledge.source.worker_link", { ...place, name: "wiki", connection_id: CONNECTION }],
      ["knowledge.source.worker_unlink", { ...place, name: "wiki" }],
      ["knowledge.source.worker_unlink", { ...place, name: "wiki", reader: "ci@git.example" }],
      ["knowledge.source.worker_unlink", { ...place, name: "wiki", reader: "" }],
    ]);
    expect(String(fetchMock.mock.calls[0][1]?.body)).toContain(`"connection_generation":"${generation}"`);
  });
});

describe("the exclusion rules client", () => {
  // Fails when a rule change is posted to another op, or the source's place and name are
  // left out of the body beside the change.
  it("setSourceRules posts the change to knowledge.source.set_rules with the source's place", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ name: "notes", changed: false }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const add = [{ kind: "title_contains" as const, value: { text: "[privileged]" } }];
    await setSourceRules(SCOPE, "notes", { add, dry_run: true });
    await setSourceRules(SCOPE, "notes", { cancel_pending: "pc_31" });
    expect(
      fetchMock.mock.calls.map(([url, init]) => {
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        return [url.split("/v1/")[1], body];
      }),
    ).toEqual([
      ["knowledge.source.set_rules", { ...SCOPE, name: "notes", add, dry_run: true }],
      ["knowledge.source.set_rules", { ...SCOPE, name: "notes", cancel_pending: "pc_31" }],
    ]);
  });
});
