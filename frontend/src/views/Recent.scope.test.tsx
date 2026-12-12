import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MemoryListResponse, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// The three "Applies to" statuses are asked of the server (`applies`); a replica a release
// behind names `applies` in `ignored_args` and lists every row, so the page keeps the rows
// whose scope tags match.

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

const everywhere = entry("a/everywhere");
const session = entry("b/session", { tags: ["scope:session"], fact_scope: "session" });
const branch = entry("c/branch", {
  tags: ["scope:branch", "branch:feat/x", "repo:0123456789"],
  fact_scope: "branch",
  fact_branch: "feat/x",
});
const person = entry("d/person", {
  tags: ["scope:person"],
  fact_scope: "person",
  fact_scope_label: "(applies to you)",
});
const MIXED = [everywhere, session, branch, person];
// The same rows from a replica a release behind: tags only.
const OLDER = MIXED.map(({ fact_scope: _s, fact_branch: _b, fact_scope_label: _l, ...row }) => row);
const SCOPED: Record<string, MemoryListEntry> = { session, branch, person };

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(),
    getMemory: vi.fn(),
    storedToken: vi.fn(() => null),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
import { listMemories } from "../api";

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
const listed = () => MIXED.map((r) => r.memory_key).filter((k) => screen.queryByText(k));

async function pick(select: string, value: string) {
  await userEvent.click(within(toolbar()).getByRole("button", { name: select }));
  await waitFor(() => expect(item(value)).not.toBeNull());
  await userEvent.click(item(value) as HTMLElement);
}

describe("Memories Applies-to statuses", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts): Promise<MemoryListResponse> => {
      const only = opts?.applies ? SCOPED[opts.applies] : undefined;
      if (only) return { entries: [only], total: 1, today: 0, truncated: false };
      return { entries: MIXED, total: 4, today: 0, truncated: false };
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
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it.each([
    ["session_only", "session", "Applies to: session-only", "b/session", "session only"],
    ["branch_only", "branch", "Applies to: branch-only", "c/branch", "branch feat/x only"],
    ["person_only", "person", "Applies to: one person", "d/person", "applies to you"],
  ])("asks the server for %s and badges the row", async (status, applies, label, key, badge) => {
    render(<Recent />);
    await screen.findByText("a/everywhere");
    await pick("Status", status);
    await waitFor(() => expect(listed()).toEqual([key]));
    const opts = vi.mocked(listMemories).mock.calls.at(-1)?.[2];
    expect(opts).toMatchObject({ applies });
    // Named, the scope fields would 422 on a replica a release behind: they come with every entry.
    expect(opts?.fields).not.toContain("fact_scope");
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent(label);
    expect(screen.getByText(badge)).toBeInTheDocument();
  });

  it("keeps the matching rows by their tags when the server does not know applies", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: OLDER,
      total: 4,
      today: 0,
      truncated: true,
      ignored_args: ["applies"],
    });
    render(<Recent />);
    await screen.findByText("a/everywhere");
    await pick("Status", "branch_only");
    await waitFor(() => expect(listed()).toEqual(["c/branch"]));
    expect(
      screen.getByText("Showing the memories kept for one branch among the newest ones read."),
    ).toBeInTheDocument();
    await pick("Status", "session_only");
    await waitFor(() => expect(listed()).toEqual(["b/session"]));
    await pick("Status", "person_only");
    await waitFor(() => expect(listed()).toEqual(["d/person"]));
  });
});
