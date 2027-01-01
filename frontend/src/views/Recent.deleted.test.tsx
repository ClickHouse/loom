import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeEntry, MemoryListEntry } from "../api";
import { useStore } from "../lib/state";
import { Recent } from "./Recent";

// "Recently deleted" swaps the list for the 14-day grace set; the page reloads its rows,
// and the toggle a keyboard user pressed keeps focus and one name.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(),
    listKnowledge: vi.fn(async () => ({ rows: [], next_cursor: null })),
    searchMemory: vi.fn(async () => ({ results: [], embedding_model: "fake" })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    restoreMemory: vi.fn(async () => ({ restored: true })),
    clearMemoryExpiry: vi.fn(async () => ({ touched: true })),
    pinMemory: vi.fn(),
    deleteMemory: vi.fn(),
    isAuthDisabled: () => false,
  };
});
import { clearMemoryExpiry, listKnowledge, listMemories, restoreMemory, type MyNamespaceEntry } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { PRIVACY_LINE } from "./recent/DeletedMemoryFooter";

const entry = (key: string, tombstoned = false): MemoryListEntry => ({
  memory_key: key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  created_at: new Date().toISOString(),
  expires_at: null,
  pinned: false,
  tags: [],
  value: `value of ${key}`,
  ...(tombstoned ? { tombstoned_at: new Date().toISOString() } : {}),
});

/** What a projecting memory.list answers: with `fields`, only those keys and the ones every
 *  entry carries (`read_projection.LIST_ENTRY_ALWAYS`, of which these rows hold
 *  `memory_key` and `expired`); without, the whole row. */
function projected(rows: MemoryListEntry[], fields: string[] | undefined): MemoryListEntry[] {
  if (!fields?.length) return rows;
  const keep = new Set([...fields, "memory_key", "expired"]);
  // Deliberate partial double: a projected row lacks the fields the page did not name.
  return rows.map((r) => Object.fromEntries(Object.entries(r).filter(([k]) => keep.has(k))) as MemoryListEntry);
}

/** Whether a read with `id` covers a row: `*` spans every user or session, and an unnamed
 *  one is `-`, as the server reads them. */
function covers(id: { user_id?: string; session_id?: string }, row: MemoryListEntry): boolean {
  const spans = (asked: string | undefined, filed: string | undefined) =>
    asked === "*" || (asked || "-") === (filed || "-");
  return spans(id.user_id, row.user_id) && spans(id.session_id, row.session_id);
}

/** A deleted document whose restore brings back the decisions `ids`. */
function deletedDoc(ids: string[]): KnowledgeEntry {
  return {
    source_uri: "docs/q4.md",
    title: "Q4 review",
    tags: [],
    ingested_at: "2026-11-01T10:00:00Z",
    chunk_count: 0,
    superseded: true,
    deleted_at: new Date().toISOString(),
    decisions_restorable_ids: ids,
  } as KnowledgeEntry;
}

// Click UI's Select items carry no option role; they are addressed by value.
const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);

describe("Recently deleted status", () => {
  beforeEach(() => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.include_tombstoned
        ? { entries: [entry("gone/key", true)], total: 1, truncated: false, today: 0 }
        : { entries: [entry("live/key")], total: 1, truncated: false, today: 1 },
    );
    useStore.setState({
      authed: true,
      whoami: { authenticated: false },
      identity: { org: "dev", namespace: "ns-a", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, identity: null });
  });

  // The Status select is Live, Pinned, Conflicted, Verified and Recently
  // deleted, in the toolbar; it replaces the header's Live | Recently deleted toggle. The
  // toolbar stays mounted through the reload, so the select keeps the focus.
  it("is the Recently deleted status, and the select keeps focus through the reload", async () => {
    render(<Recent />);
    await screen.findByText("live/key");
    expect(screen.queryByRole("group", { name: "Memories shown" })).toBeNull();
    const toolbar = screen.getByLabelText("Search and filters");
    const status = within(toolbar).getByRole("button", { name: /^Status / });
    expect(status).toHaveTextContent("Live");
    status.focus();
    await userEvent.click(status);
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    for (const value of ["live", "pinned", "verified"]) expect(item(value)).not.toBeNull();
    await userEvent.click(item("deleted") as HTMLElement);
    await screen.findByText("gone/key");
    expect(screen.queryByText("live/key")).toBeNull();
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({
      include_tombstoned: true,
      deletedOnly: true,
      fields: expect.arrayContaining(["expires_at"]),
    });
    const after = within(screen.getByLabelText("Search and filters")).getByRole("button", { name: /^Status / });
    expect(after).toBe(status);
    expect(after).toHaveTextContent("Recently deleted");
    await waitFor(() => expect(after).toHaveFocus());
    expect(screen.getByLabelText("Search and filters")).toHaveTextContent("1 match");
  });

  it("says so when nothing was deleted, and goes back to the live list", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.include_tombstoned
        ? { entries: [], total: 0, truncated: false, today: 0 }
        : { entries: [entry("live/key")], total: 1, truncated: false, today: 1 },
    );
    render(<Recent />);
    await screen.findByText("live/key");
    await userEvent.click(screen.getAllByRole("button", { name: /^Status / })[0]);
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    expect(await screen.findByText("No recently deleted memories")).toBeInTheDocument();
    // Fails when the empty state promises a restore of every deleted memory.
    expect(
      screen.getByText("A deleted memory can be restored from here for 14 days, unless its text is refused."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show live memories" }));
    expect(await screen.findByText("live/key")).toBeInTheDocument();
  });

  // The page reads the filter the cards follow: a `tag:` still being typed changes nothing
  // until the typing delay has passed.
  it("keeps the empty state while a tag is typed", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.include_tombstoned
        ? { entries: [], total: 0, truncated: false, today: 0 }
        : { entries: [entry("live/key")], total: 1, truncated: false, today: 1 },
    );
    render(<Recent />);
    await screen.findByText("live/key");
    await userEvent.click(screen.getAllByRole("button", { name: /^Status / })[0]);
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    await screen.findByText("No recently deleted memories");
    await userEvent.type(screen.getByLabelText("Search memories"), "tag:x");
    expect(screen.getByText("No recently deleted memories")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("No recently deleted memories")).toBeNull());
    // The status is a filter too, so the row names the filters in force, not the tag alone.
    expect(await screen.findByText(/No memories match/)).toHaveTextContent("No memories match the filters in force");
  });

  it("shows the restore countdown for an expired keyword match outside the loaded page", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      const match = {
        ...entry("other/key"),
        expired: true,
        expires_at: opts?.fields?.includes("expires_at") ? new Date(Date.now() - 86_400_000).toISOString() : null,
      };
      const first = opts?.deletedOnly ? entry("gone/key", true) : entry("live/key");
      return { entries: [opts?.contains ? match : first], total: 1, today: 0, truncated: false };
    });
    render(<Recent />);
    await screen.findByText("live/key");
    await userEvent.click(screen.getByRole("button", { name: /^Status / }));
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    await screen.findByText("gone/key");
    await userEvent.type(screen.getByLabelText("Search memories"), "other");
    await screen.findByText("other/key");
    expect(screen.getByText("Expired · 13 days left to restore")).toBeInTheDocument();
  });

  // A search is not read again when the Status changes, so one typed under Live has read the
  // fields an expired match's restore countdown needs.
  it("keeps an expired match's restore countdown when a search typed under Live turns to Recently deleted", async () => {
    vi.mocked(listMemories).mockClear();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      const match = {
        ...entry("other/key"),
        expired: true,
        expires_at: new Date(Date.now() - 86_400_000).toISOString(),
      };
      const first = opts?.deletedOnly ? entry("gone/key", true) : entry("live/key");
      return {
        entries: projected([opts?.contains ? match : first], opts?.fields),
        total: 1,
        today: 0,
        truncated: false,
      };
    });
    const keywordReads = () => vi.mocked(listMemories).mock.calls.filter(([, , o]) => o?.contains === "other");
    render(<Recent />);
    await screen.findByText("live/key");
    await userEvent.type(screen.getByLabelText("Search memories"), "other");
    await waitFor(() => expect(keywordReads()).toHaveLength(1));
    expect(screen.queryByText("other/key")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /^Status / }));
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    await screen.findByText("other/key");
    expect(screen.getByText("Expired · 13 days left to restore")).toBeInTheDocument();
    expect(keywordReads()).toHaveLength(1);
  });

  // Fails when Recently deleted reads a field of a cascade's decision that no list of the
  // page names: the projection drops it, as the server does. The decision's id, which a
  // replica a release behind refuses by name, comes from a read that names no field.
  it("says what the decision cascade did, from the fields the page names", async () => {
    const decision = (key: string, trace: string, id: string): MemoryListEntry => ({
      ...entry(key, true),
      source_trace: trace,
      memory_id: id,
    });
    const gone = [
      decision("dec/purged", "decision_cascade:privacy:removed", "m-p"),
      decision("dec/retired", "decision_cascade:deleted", "m-r"),
    ];
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      const rows = opts?.include_tombstoned
        ? gone.filter((r) => !opts.source_trace || r.source_trace === opts.source_trace)
        : [entry("live/key")];
      return { entries: projected(rows, opts?.fields), total: rows.length, truncated: false, today: 0 };
    });
    vi.mocked(listMemories).mockClear();
    vi.mocked(listKnowledge).mockResolvedValue({ rows: [deletedDoc(["m-r"])], next_cursor: null });
    render(<Recent />);
    await screen.findByText("live/key");
    await userEvent.click(screen.getByRole("button", { name: /^Status / }));
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    const row = async (key: string) => (await screen.findByText(key)).closest<HTMLElement>(".list-row") as HTMLElement;
    const purged = await row("dec/purged");
    expect(within(purged).getByText(PRIVACY_LINE)).toBeInTheDocument();
    expect(within(purged).queryByRole("button", { name: /Restore/ })).toBeNull();
    const retired = await row("dec/retired");
    expect(await within(retired).findByRole("button", { name: "Restore its document…" })).toBeInTheDocument();
    expect(
      within(retired).getByText(/^Retired because its source document Q4 review was deleted\./),
    ).toBeInTheDocument();
    const idRead = vi.mocked(listMemories).mock.calls.find(([, , o]) => o?.source_trace === "decision_cascade:deleted");
    expect(idRead?.[2]?.fields).toBeUndefined();
  });

  // Fails when the id read covers fewer writers than the list it fills: a decision filed
  // under a person's own user and session maps to its document too.
  it("reads the id of a retired decision another writer filed", async () => {
    const retired: MemoryListEntry = {
      ...entry("dec/retired", true),
      agent: "claude",
      user_id: "ada",
      session_id: "s-1",
      source_trace: "decision_cascade:deleted",
      memory_id: "m-r",
    };
    vi.mocked(listMemories).mockClear();
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => {
      const all = opts?.include_tombstoned
        ? [retired].filter((r) => !opts.source_trace || r.source_trace === opts.source_trace)
        : [entry("live/key")];
      const rows = all.filter((r) => covers(id, r));
      return { entries: projected(rows, opts?.fields), total: rows.length, truncated: false, today: 0 };
    });
    vi.mocked(listKnowledge).mockResolvedValue({ rows: [deletedDoc(["m-r"])], next_cursor: null });
    render(<Recent />);
    await screen.findByText("live/key");
    await userEvent.click(screen.getByRole("button", { name: /^Status / }));
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    const row = (await screen.findByText("dec/retired")).closest<HTMLElement>(".list-row") as HTMLElement;
    expect(await within(row).findByRole("button", { name: "Restore its document…" })).toBeInTheDocument();
  });

  // The UTC rule itself is daysLeftToRestore's (lib/format.test.ts). The row's trace does
  // not say what deleted it, so the days come with what stops a restore.
  it("a deleted row says how many days are left to restore it", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-10-18T12:00:00Z"));
    try {
      vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
        opts?.include_tombstoned
          ? {
              entries: [{ ...entry("gone/key"), tombstoned_at: "2026-10-17 06:00:00" }],
              total: 1,
              truncated: false,
              today: 0,
            }
          : { entries: [entry("live/key")], total: 1, truncated: false, today: 1 },
      );
      render(<Recent />);
      await screen.findByText("live/key");
      await userEvent.click(screen.getAllByRole("button", { name: /^Status / })[0]);
      await waitFor(() => expect(item("deleted")).not.toBeNull());
      await userEvent.click(item("deleted") as HTMLElement);
      expect(await screen.findByText(/13 days left to restore, unless its text is refused$/)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("an expired memory whose deletion is not written yet", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    useStore.setState({ whoami: null, identity: null });
  });

  // Fails when it shows among the live memories, reads as deleted, or when Restore leaves
  // the expiry that is about to delete it.
  it("is recently deleted, says it expired, and Restore clears its expiry", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-23T12:00:00Z"));
    const gone: MemoryListEntry = {
      ...entry("gone/key"),
      agent: "claude",
      user_id: "ada",
      session_id: "s-1",
      expires_at: "2026-12-23 11:59:00",
      expired: true,
    };
    vi.mocked(listMemories).mockResolvedValue({
      entries: [entry("live/key"), gone],
      total: 2,
      truncated: false,
      today: 2,
    });
    useStore.setState({
      authed: true,
      whoami: { authenticated: false },
      identity: { org: "dev", namespace: "ns-a", agent: "loom-ui" },
      view: "memories",
    });
    render(<Recent />);
    await screen.findByText("live/key");
    expect(screen.queryByText("gone/key")).toBeNull();
    await userEvent.click(screen.getAllByRole("button", { name: /^Status / })[0]);
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    const row = (await screen.findByText("gone/key")).closest<HTMLElement>(".list-row") as HTMLElement;
    expect(screen.queryByText("live/key")).toBeNull();
    expect(row).toHaveAttribute("data-deleted");
    expect(within(row).getByText("Expired")).toBeInTheDocument();
    expect(within(row).getByText("Expired · 14 days left to restore")).toBeInTheDocument();
    vi.mocked(restoreMemory).mockClear();
    await userEvent.click(within(row).getByRole("button", { name: "Restore" }));
    await waitFor(() =>
      expect(clearMemoryExpiry).toHaveBeenCalledWith({ org: "dev", namespace: "ns-a", agent: "claude" }, "gone/key", {
        user_id: "ada",
        session_id: "s-1",
      }),
    );
    expect(restoreMemory).not.toHaveBeenCalled();
  });
});

describe("Memories list writes by role", () => {
  const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
    namespace: "ns-a",
    role,
    status: "active",
    visibility: "private",
    description: "",
    joined_at: null,
    is_new: false,
  });
  function seed(role: MyNamespaceEntry["role"]) {
    resetNamespaceRoleCache();
    vi.mocked(restoreMemory).mockClear();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.include_tombstoned
        ? { entries: [entry("gone/key", true)], total: 1, truncated: false, today: 0 }
        : { entries: [entry("live/key")], total: 1, truncated: false, today: 1 },
    );
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "p@example.com", org: "dev", roles: ["USER"], namespaces: ["ns-a"] },
      myNamespaces: [grant(role)],
      identity: { org: "dev", namespace: "ns-a", agent: "loom-ui" },
      view: "memories",
    });
  }
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });
  async function showDeleted() {
    await userEvent.click(screen.getAllByRole("button", { name: /^Status / })[0]);
    await waitFor(() => expect(item("deleted")).not.toBeNull());
    await userEvent.click(item("deleted") as HTMLElement);
    await screen.findByText("gone/key");
  }

  it("shows a viewer Restore unavailable with why, sends nothing, and offers no selection", async () => {
    seed("viewer");
    render(<Recent />);
    await screen.findByText("live/key");
    // The selection holds only Pin and Delete, which a viewer cannot call.
    expect(screen.queryByRole("checkbox", { name: "Select live/key" })).toBeNull();
    await showDeleted();
    const restore = screen.getByRole("button", { name: "Restore" });
    expect(restore).toHaveAttribute("aria-disabled", "true");
    expect(restore).toHaveAccessibleDescription("Needs writer on ns-a. An admin of it can grant that.");
    await userEvent.click(restore);
    expect(restoreMemory).not.toHaveBeenCalled();
  });

  it("drops the selection bar when the role falls short with rows selected", async () => {
    seed("writer");
    render(<Recent />);
    await userEvent.click(await screen.findByRole("checkbox", { name: "Select live/key" }));
    expect(await screen.findByRole("button", { name: /^Delete/ })).toBeInTheDocument();
    act(() => useStore.setState({ myNamespaces: [grant("viewer")] }));
    await waitFor(() => expect(screen.queryByRole("checkbox", { name: "Select live/key" })).toBeNull());
    expect(screen.queryByRole("button", { name: /^Delete/ })).toBeNull();
  });

  it("lets a writer restore a deleted memory and select rows", async () => {
    seed("writer");
    render(<Recent />);
    await screen.findByText("live/key");
    expect(screen.getByRole("checkbox", { name: "Select live/key" })).toBeInTheDocument();
    await showDeleted();
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(restoreMemory).toHaveBeenCalled());
  });
});
