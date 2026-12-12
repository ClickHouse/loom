import { afterEach, describe, expect, it, vi } from "vitest";
import { deleteRepoGroup, listRepoGroups, setRepoGroup } from "./repoGroups";

// The three requests of the repository groups client: what each sends.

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

const GROUP = {
  repo_group: "platform",
  members: ["code-orders", "code-web"],
  description: "Checkout",
  readable: true,
  maintainer: true,
  unreadable: [],
  hidden_members: 0,
  not_indexed: 0,
  version: 7,
  updated_at: "2026-01-01T00:00:00+00:00",
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the repository groups client", () => {
  // Fails if the list sends a namespace it was not given, which would narrow the answer to
  // the groups holding an empty name, or drops the one it was given.
  it("lists the org's groups, or those holding a namespace", async () => {
    let fetchMock = stubFetch({ groups: [GROUP] });
    expect(await listRepoGroups("acme")).toEqual([GROUP]);
    expect(sent(fetchMock)).toEqual({
      url: expect.stringMatching(/\/v1\/code\.repo_group\.list$/),
      body: { org: "acme" },
    });
    vi.unstubAllGlobals();
    fetchMock = stubFetch({ groups: [] });
    expect(await listRepoGroups("acme", "code-web")).toEqual([]);
    expect(sent(fetchMock).body).toEqual({ org: "acme", namespace: "code-web" });
  });

  // Fails if the set drops the version the page read: the server would then replace a
  // group another maintainer changed since, instead of answering 409.
  it("sets the members in order with the version read", async () => {
    const fetchMock = stubFetch({ group: GROUP, created: false, added: ["code-web"], removed: [] });
    const answer = await setRepoGroup("acme", "platform", ["code-orders", "code-web"], "Checkout", 6);
    expect(answer.added).toEqual(["code-web"]);
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/code\.repo_group\.set$/);
    expect(body).toEqual({
      org: "acme",
      repo_group: "platform",
      members: ["code-orders", "code-web"],
      description: "Checkout",
      if_version: 6,
    });
  });

  // Fails if a create sends no version: 0 is what makes a taken name answer 409 instead of
  // replacing the group that holds it.
  it("creates only with version 0", async () => {
    const fetchMock = stubFetch({ group: GROUP, created: true, added: [], removed: [] });
    await setRepoGroup("acme", "platform", ["code-orders", "code-web"], "", 0);
    expect(sent(fetchMock).body).toMatchObject({ if_version: 0, description: "" });
  });

  it("deletes the group by name", async () => {
    const fetchMock = stubFetch({ repo_group: "platform", deleted: true, members: GROUP.members });
    expect((await deleteRepoGroup("acme", "platform")).members).toEqual(GROUP.members);
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/code\.repo_group\.delete$/);
    expect(body).toEqual({ org: "acme", repo_group: "platform" });
  });
});
