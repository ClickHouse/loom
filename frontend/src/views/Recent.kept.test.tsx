import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MemoryListResponse, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// Kept for you is the server's filter (`kept_only`): only the server can tell which rows are
// kept for the reader, so the page shows its answer alone, and none from a server a release
// behind, which names `kept_only` in `ignored_args` and lists every row. `status=kept` in the
// address opens the page on it, as the session-start line's link does.

const entry = (memory_key: string, over: Partial<MemoryListEntry> = {}): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  version_text: "1",
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "claude-code",
  user_id: "-",
  session_id: "s1",
  value: `value of ${memory_key}`,
  ...over,
});

const LIVE = [entry("a/shared"), entry("b/shared")];
const KEPT = [entry("c/kept", { agent: "acme-bot" }), entry("d/kept")];
const KEYS = [...LIVE, ...KEPT].map((r) => r.memory_key);

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(),
    searchMemory: vi.fn(async () => ({ results: [], embedding_model: "fake" })),
    getMemory: vi.fn(),
    storedToken: vi.fn(() => null),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
import { listMemories, searchMemory } from "../api";

const owner: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const row: MyNamespaceEntry = {
  namespace: "team",
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
const toolbar = () => screen.getByLabelText("Search and filters");
const status = () => within(toolbar()).getByRole("button", { name: /^Status / });
const listed = () => KEYS.filter((k) => screen.queryByText(k));
const statusParam = () => new URLSearchParams(location.search).get("status");
const keptReads = () => vi.mocked(listMemories).mock.calls.filter(([, , opts]) => opts?.keptOnly);

async function pick(value: string) {
  await userEvent.click(status());
  await waitFor(() => expect(item(value)).not.toBeNull());
  await userEvent.click(item(value) as HTMLElement);
}

describe("Memories Kept for you status", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts): Promise<MemoryListResponse> => {
      if (opts?.keptOnly) return { entries: KEPT, total: KEPT.length, today: 0, truncated: false };
      return { entries: [...LIVE, ...KEPT], total: 4, today: 0, truncated: false };
    });
    useStore.setState({
      authed: true,
      whoami: owner,
      myNamespaces: [row],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    history.replaceState(null, "", "/");
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("status=kept opens on Kept for you and lists the server's kept read alone", async () => {
    history.replaceState(null, "", "/memories?namespace=team&status=kept");
    render(<Recent />);
    await waitFor(() => expect(listed()).toEqual(["c/kept", "d/kept"]));
    expect(status()).toHaveTextContent("Kept for you");
    const [id, , opts] = keptReads()[0] ?? [];
    // Every writer's rows: a kept row is the reader's whoever wrote it.
    expect(id).toMatchObject({ namespace: "team", user_id: "*", session_id: "*" });
    expect(opts).toMatchObject({ keptOnly: true, undecidedOnly: false, pinnedOnly: false });
    expect(opts?.agent).toBeUndefined();
    expect(toolbar()).toHaveTextContent("2 matches");
  });

  it("picking Kept for you writes status=kept, and Live takes it off", async () => {
    history.replaceState(null, "", "/memories?namespace=team");
    render(<Recent />);
    await waitFor(() => expect(listed()).toEqual(KEYS));
    expect(keptReads()).toEqual([]);
    await pick("kept");
    await waitFor(() => expect(listed()).toEqual(["c/kept", "d/kept"]));
    expect(statusParam()).toBe("kept");
    expect(new URLSearchParams(location.search).get("namespace")).toBe("team");
    await pick("live");
    await waitFor(() => expect(listed()).toEqual(KEYS));
    expect(statusParam()).toBeNull();
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]?.keptOnly).toBe(false);
  });

  it("Back from the kept link to the page without one puts Live back", async () => {
    history.replaceState(null, "", "/memories?namespace=team");
    render(<Recent />);
    await waitFor(() => expect(listed()).toEqual(KEYS));
    act(() => useStore.getState().navigate("memories", { query: { status: "kept" } }));
    await waitFor(() => expect(status()).toHaveTextContent("Kept for you"));
    await waitFor(() => expect(listed()).toEqual(["c/kept", "d/kept"]));
    history.back();
    await waitFor(() => expect(status()).toHaveTextContent("Live"));
    await waitFor(() => expect(listed()).toEqual(KEYS));
    expect(statusParam()).toBeNull();
  });

  it("adds no search hit from outside the server's kept read", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts): Promise<MemoryListResponse> => {
      // The keyword half of a search reads every row that holds the words, kept or not.
      if (opts?.contains)
        return { entries: [entry("a/shared"), entry("d/kept")], total: 2, today: 0, truncated: false };
      if (opts?.keptOnly) return { entries: KEPT, total: KEPT.length, today: 0, truncated: false };
      return { entries: [...LIVE, ...KEPT], total: 4, today: 0, truncated: false };
    });
    history.replaceState(null, "", "/memories?namespace=team&status=kept");
    render(<Recent />);
    await waitFor(() => expect(listed()).toEqual(["c/kept", "d/kept"]));
    await userEvent.type(screen.getByLabelText("Search memories"), "value");
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    // The search's kept hit stays, and its hit from outside the kept read is not added.
    await waitFor(() => expect(listed()).toEqual(["d/kept"]));
    expect(vi.mocked(listMemories).mock.calls.some(([, , opts]) => opts?.contains === "value")).toBe(true);
  });

  it("a server a release behind lists no row and says kept needs a newer server", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [...LIVE, ...KEPT],
      total: 4,
      today: 0,
      truncated: false,
      ignored_args: ["kept_only"],
    });
    history.replaceState(null, "", "/memories?namespace=team&status=kept");
    render(<Recent />);
    expect(await screen.findByText("Kept memories need a newer server")).toBeInTheDocument();
    expect(keptReads().length).toBeGreaterThan(0);
    expect(listed()).toEqual([]);
    expect(screen.queryByText(/No memories match/)).not.toBeInTheDocument();
  });
});
