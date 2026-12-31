import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, SearchHit, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { listMemories, searchMemory } from "../api";
import { axeViolations } from "../test/axe";
import { RecallLab } from "./RecallLab";
import { Recent } from "./Recent";

// Recall Lab explains the list the Memories page shows for a query: the same rows in the
// same order — keyword matches newest first, then the ranked hits they do not hold.

const entry = (memory_key: string): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "claude-desktop",
  user_id: "-",
  session_id: "-",
  value: `value of ${memory_key}`,
  version_text: "v1",
});

const hit = (memory_key: string, rank_score: number): SearchHit => ({
  memory_key,
  memory_type: "semantic",
  content_excerpt: `value of ${memory_key}`,
  distance: 0.4,
  similarity: 0.6,
  rank_score,
  confidence: 1,
  agent: "claude-desktop",
  user_id: "-",
  session_id: "-",
  score_components: { semantic: 0.6 },
  version_text: "v1",
});

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(async (_id: unknown, _limit?: number, opts?: { contains?: string }) =>
      opts?.contains
        ? {
            entries: [{ ...entry("newer_azure"), session_id: "s1" }, entry("older_azure")],
            total: 2,
            today: 0,
            truncated: false,
            namespace_version: "1",
          }
        : {
            entries: [entry("newer_azure"), entry("older_azure"), entry("blob_storage")],
            total: 3,
            today: 0,
            truncated: false,
          },
    ),
    searchMemory: vi.fn(async () => ({
      results: [hit("older_azure", 0.9), hit("blob_storage", 0.7)],
      embedding_model: "m",
    })),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    listConflicts: vi.fn(async () => ({ rows: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    listSearchTraceLog: vi.fn(async () => ({ rows: [] })),
    isAuthDisabled: () => false,
  };
});

const admin: WhoAmI = {
  authenticated: true,
  subject: "a@example.com",
  org: "dev",
  roles: ["ADMIN"],
  namespaces: ["alice"],
};

const shownKeys = () => screen.getAllByText(/^(newer_azure|older_azure|blob_storage)$/).map((el) => el.textContent);

describe("Recall Lab and the Memories list", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [
        {
          namespace: "alice",
          role: "admin",
          status: "active",
          visibility: "private",
          description: "",
          joined_at: null,
          is_new: false,
        },
      ],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      recallRunFilter: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("show the same rows in the same order for one query", async () => {
    useStore.setState({ view: "memories" });
    render(<Recent />);
    await screen.findByText("blob_storage");
    await userEvent.type(screen.getByLabelText("Search memories"), "Azure");
    await waitFor(() => expect(shownKeys()).toEqual(["newer_azure", "older_azure", "blob_storage"]));
    const memories = shownKeys();
    await waitFor(() =>
      expect(vi.mocked(listMemories).mock.calls.some(([, , opts]) => opts?.contains === "Azure")).toBe(true),
    );
    const request = vi.mocked(listMemories).mock.calls.find(([, , opts]) => opts?.contains)?.[0];
    expect(request).toMatchObject({ user_id: "*", session_id: "*" });
    vi.mocked(listMemories).mockClear();
    cleanup();

    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(shownKeys()).toEqual(memories));
    expect(vi.mocked(listMemories).mock.calls[0]?.[0]).toEqual(request);
    // The keyword rows say why they lead; the ranked one says what ranked it.
    expect(screen.getAllByText("keyword match")).toHaveLength(2);
    expect(screen.getAllByText("semantic +0.60")).toHaveLength(2);
  });

  it("keeps both reads in the session a proxy token requires", async () => {
    useStore.setState({ view: "recall", whoami: { ...admin, read_scope: "own_session", read_user_pinned: true } });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Session id"), "s1{Enter}");
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(listMemories).toHaveBeenCalled());
    const keyword = vi.mocked(listMemories).mock.calls[0]?.[0];
    const ranked = vi.mocked(searchMemory).mock.calls[0]?.[2];
    expect(keyword?.session_id).toBe("s1");
    expect(keyword?.user_id).toBeUndefined();
    expect(ranked?.session_id).toBe("s1");
    expect(ranked?.user_id).toBeUndefined();
  });

  it("shows one row for a memory the keyword read and a legacy ranked hit both hold", async () => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s" };
    const page = { entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(listMemories).mockResolvedValueOnce(page); // the lookup finds the same row
    // A legacy hit names its agent but not the user or session.
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await screen.findByText("keyword match");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(1));
    // The merged row keeps the ranked hit's score.
    await waitFor(() => expect(screen.getByText("0.900")).toBeTruthy());
  });

  it("keeps a legacy hit with its own text when the keyword row shows another revision", async () => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s", version_text: "v2" };
    held.value = "Azure cache uses provider B";
    const page = { entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [
        {
          ...hit("older_azure", 0.9),
          content_excerpt: "Azure cache uses provider A",
          version_text: "v1",
          user_id: undefined,
          session_id: undefined,
        },
      ],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await screen.findByText("Azure cache uses provider B");
    await waitFor(() => expect(screen.getByText("Azure cache uses provider A")).toBeTruthy());
    expect(screen.getAllByText("older_azure")).toHaveLength(2);
    expect(screen.getAllByText("0.900")).toHaveLength(1); // the score stays on the ranked hit's own row
  });

  it.each([
    ["the keyword row", { version_text: undefined }, {}],
    ["the hit", {}, { version_text: undefined }],
    ["both", { version_text: undefined }, { version_text: undefined }],
  ])("does not merge a legacy hit when the revision is missing on %s", async (_n, mine, theirs) => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s", ...mine };
    const page = { entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    // A hit with no revision is never looked up.
    if (!("version_text" in theirs)) vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined, ...theirs }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(2));
  });

  it("does not merge a named-writer hit that holds another revision", async () => {
    const held = { ...entry("older_azure"), version_text: "v2" };
    held.value = "Azure cache uses provider B";
    vi.mocked(listMemories).mockResolvedValueOnce({
      entries: [held],
      total: 1,
      today: 0,
      truncated: false,
      namespace_version: "1",
    });
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), content_excerpt: "Azure cache uses provider A", version_text: "v1" }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await screen.findByText("Azure cache uses provider B");
    expect(screen.getByText("Azure cache uses provider A")).toBeTruthy();
    const keys = screen.getAllByRole("button", { name: "older_azure" }) as HTMLButtonElement[];
    expect(keys).toHaveLength(2);
    // Only the keyword row at revision 2 opens the inspector; the older ranked row is preview-only.
    expect(keys.map((b) => b.disabled)).toEqual([false, true]);
  });

  it("keeps a legacy hit that another writer's row of the same key holds", async () => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s" };
    const other = { ...entry("older_azure"), user_id: "v", session_id: "t" };
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" })
      .mockResolvedValueOnce({ entries: [other], total: 1, today: 0, truncated: false, namespace_version: "1" });
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(2));
  });

  it("keeps a legacy hit as a preview when several keyword rows share its key", async () => {
    const rows = ["s1", "s2"].map((session_id) => ({ ...entry("older_azure"), user_id: "u", session_id }));
    vi.mocked(listMemories).mockResolvedValueOnce({
      entries: rows,
      total: 2,
      today: 0,
      truncated: false,
      namespace_version: "1",
    });
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(3));
    // the lookup finds two rows at the hit's revision and names no writer
    await waitFor(() => expect(vi.mocked(listMemories)).toHaveBeenCalledTimes(2));
  });

  it("merges a legacy hit into the one keyword row that holds its revision when the key has several", async () => {
    const rows = [
      { ...entry("older_azure"), user_id: "u", session_id: "s1", version_text: "v1" },
      { ...entry("older_azure"), user_id: "u", session_id: "s2", version_text: "v2" },
    ];
    const page = { entries: rows, total: 2, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(listMemories).mockResolvedValueOnce(page); // the lookup reads both rows
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), version_text: "v2", user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(2));
    expect(screen.getAllByText("0.900")).toHaveLength(1);
  });

  it("draws the rows while a writer lookup hangs", async () => {
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [], total: 0, today: 0, truncated: false, namespace_version: "1" })
      .mockReturnValueOnce(new Promise(() => {}));
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("solo_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    expect(await screen.findByText("solo_azure")).toBeTruthy();
  });

  it("shows a high keyword match as sensitive, not as an empty row", async () => {
    vi.mocked(listMemories).mockResolvedValueOnce({
      entries: [{ ...entry("vault_azure"), value: null, value_truncated: true, sensitivity: "high" }],
      total: 1,
      today: 0,
      truncated: false,
    });
    vi.mocked(searchMemory).mockResolvedValueOnce({ results: [], embedding_model: "m" });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    expect(await screen.findByText("Sensitive: open it to read")).toBeTruthy();
  });

  it("keep the keyword rows when the ranked search fails", async () => {
    vi.mocked(searchMemory).mockRejectedValueOnce(new Error("search down"));
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(shownKeys()).toEqual(["newer_azure", "older_azure"]));
    expect(screen.getByText(/Ranked search failed .*; showing the keyword matches only\./)).toBeInTheDocument();
  });

  it("send the text the Memories list sends: whitespace collapsed, tag: and agent: left out", async () => {
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    fireEvent.change(screen.getByLabelText("Recall query"), {
      target: { value: "  tag:prod  Azure\tblob  agent:ci " },
    });
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    expect(vi.mocked(searchMemory).mock.calls.at(-1)?.[1]).toBe("Azure blob");
    const contains = vi
      .mocked(listMemories)
      .mock.calls.map((c) => (c[2] as { contains?: string } | undefined)?.contains);
    expect(contains).toContain("Azure blob");
  });

  describe("the caller's private notes", () => {
    const HOME = "personal-a";
    const NOTE = /Your own private notes are among them: your team cannot read them, your organisation's admins can\./;
    // Saved with no agent, user or session: a team row like it would need a writer lookup.
    const own = { agent: "-", user_id: "-", session_id: "-", private: true };
    const ownHit = (key: string, similarity: number): SearchHit => ({
      ...hit(key, similarity),
      ...own,
      similarity,
      namespace: HOME,
      score_components: { foreign: 1 },
    });
    const listed = (entries: MemoryListEntry[], notes: MemoryListEntry[] = []) => ({
      entries,
      total: entries.length,
      today: 0,
      truncated: false,
      namespace_version: "1",
      ...(notes.length ? { private_entries: notes, private_total: notes.length, private_namespace: HOME } : {}),
    });
    const openRecall = () => {
      useStore.setState({ view: "recall", inspectedMemoryKey: null });
      const { container } = render(<RecallLab />);
      fireEvent.change(screen.getByLabelText("Recall query"), { target: { value: "Azure" } });
      return container;
    };
    const table = () => screen.findByRole("table", { name: "Recall scores" });
    const keys = (t: HTMLElement) =>
      within(t)
        .getAllByRole("row")
        .slice(1)
        .map((row) => within(row).getAllByRole("button")[0].textContent);

    // Fails when the tab leaves out what the Memories list and an agent get, moves a team row,
    // or looks up the writer of a note.
    it("are among the rows, in the list's places, with a badge", async () => {
      vi.mocked(listMemories).mockResolvedValueOnce(
        listed(
          [{ ...entry("newer_azure"), created_at: "2026-09-20T09:00:00Z" }, entry("older_azure")],
          [{ ...entry("my_azure"), ...own, created_at: "2026-09-19T09:00:00Z" }],
        ),
      );
      vi.mocked(searchMemory).mockResolvedValueOnce({
        results: [hit("older_azure", 0.9), hit("blob_storage", 0.7), { ...hit("weaker", 0.5), similarity: 0.3 }],
        // The first is the note the keyword list holds: one row for both.
        private_results: [ownHit("my_azure", 0.8), ownHit("my_blob", 0.5)],
        embedding_model: "m",
      });
      const page = openRecall();
      const t = await table();
      expect(keys(t)).toEqual(["newer_azure", "my_azure", "older_azure", "blob_storage", "my_blob", "weaker"]);
      expect(within(t).getAllByText("Private")).toHaveLength(2);
      for (const key of ["my_azure", "my_blob"])
        expect(within(t).getByText(key).closest("tr")).toHaveTextContent("Private");
      expect(page).toHaveTextContent(NOTE);
      expect(await axeViolations(page)).toEqual([]);
      expect(listMemories).toHaveBeenCalledTimes(1);

      await userEvent.click(within(t).getByRole("button", { name: "my_blob" }));
      expect(useStore.getState().inspectedMemoryKey).toBe("my_blob");
      expect(useStore.getState().inspectedScope).toEqual({ namespace: HOME, exact: true });
    });

    it("answer a query alone: no empty state, no report offer and no word on an abstained search", async () => {
      vi.mocked(listMemories).mockResolvedValueOnce(listed([]));
      vi.mocked(searchMemory).mockImplementationOnce(async (_id, _q, opts) => {
        opts?.onRequestId?.("req-1");
        return { results: [], private_results: [ownHit("my_azure", 0.8)], abstain: true, embedding_model: "m" };
      });
      openRecall();
      expect(keys(await table())).toEqual(["my_azure"]);
      expect(screen.queryByText("No candidates")).toBeNull();
      expect(screen.queryByRole("button", { name: "Report missing knowledge…" })).toBeNull();
      expect(screen.queryByText(/the search abstained/)).toBeNull();
    });

    it("show under an abstained search, which holds only the namespace's rows back", async () => {
      vi.mocked(listMemories).mockResolvedValueOnce(listed([]));
      vi.mocked(searchMemory).mockResolvedValueOnce({
        results: [hit("blob_storage", 0.7), hit("older_azure", 0.6)],
        private_results: [ownHit("my_azure", 0.8)],
        abstain: true,
        embedding_model: "m",
      });
      openRecall();
      expect(keys(await table())).toEqual(["my_azure"]);
      expect(screen.getByText(/No confident match — the search abstained on this query/)).toHaveTextContent(
        "The memories not marked Private are the nearest ones, not real matches.",
      );
      await userEvent.click(screen.getByRole("button", { name: "Show 2 anyway" }));
      expect(keys(await table())).toEqual(["my_azure", "blob_storage", "older_azure"]);
    });

    it("leave the tab as it is when the answer has none", async () => {
      const page = openRecall();
      await table();
      expect(screen.queryByText("Private")).toBeNull();
      expect(page).not.toHaveTextContent(NOTE);
    });
  });
});
