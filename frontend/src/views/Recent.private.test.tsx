import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// A person's own private notes about a team, which the server answers beside the first page
// of the team's rows: each stands at its date on one page, and the team's counts and the bulk
// actions leave them out. The real client reads a server that pages as memory.list does.

const HOME = "person-home";
const TEAM = "team";

const at = (minutes: number) => new Date(Date.UTC(2026, 8, 18, 12) - minutes * 60_000).toISOString();
const row = (memory_key: string, minutes: number, over: Partial<MemoryListEntry> = {}): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  version_text: "1",
  created_at: at(minutes),
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "bot",
  user_id: "-",
  session_id: "-",
  value: `value of ${memory_key}`,
  ...over,
});
const note = (memory_key: string, minutes: number, over: Partial<MemoryListEntry> = {}) =>
  row(memory_key, minutes, { private: true, private_to: TEAM, tags: [`private-to:${TEAM}`], ...over });
const many = (n: number) => Array.from({ length: n }, (_, i) => row(`team_${i}`, i * 10));

interface Asked {
  op: string;
  namespace: string;
  offset?: number;
  limit: number;
  contains?: string;
  private_to?: string;
}

/** A server that could not read the notes, once set. */
let unread = false;

/** A server holding `team` and the reader's `notes`, both newest first; what it was asked. */
function serve(team: MemoryListEntry[], notes: MemoryListEntry[], pageCap = 1000) {
  const asked: Asked[] = [];
  const answer = (q: Asked) => {
    if (q.op === "memory.search") {
      const hit = (e: MemoryListEntry, namespace: string, similarity: number) => ({
        ...e,
        namespace,
        content_excerpt: String(e.value),
        similarity,
        distance: 1 - similarity,
        rank_score: similarity,
      });
      return {
        results: team.slice(0, 2).map((e, i) => hit(e, TEAM, 0.8 - i * 0.4)),
        private_results: notes.slice(0, 1).map((e) => hit(e, HOME, 0.6)),
      };
    }
    if (q.op !== "memory.list") return {};
    const holds = (e: MemoryListEntry) => !q.contains || String(e.value).includes(q.contains);
    const rows = (q.namespace === HOME ? notes : team).filter(holds);
    const own = q.namespace === TEAM && !q.offset ? notes.filter(holds) : [];
    const offset = q.offset ?? 0;
    const page = rows.slice(offset, offset + Math.min(q.limit, pageCap));
    return {
      entries: page,
      rows_read: page.length,
      total: rows.length,
      today: 0,
      truncated: offset + page.length < rows.length,
      namespace_version: "1",
      ...(unread ? { degraded: ["memory.list: private_notes_unread (timeout)"] } : {}),
      ...(own.length > 0 && !unread
        ? { private_entries: own.slice(0, 50), private_total: own.length, private_namespace: HOME }
        : {}),
    };
  };
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const q = { op: url.replace("/v1/", ""), ...JSON.parse(String(init?.body ?? "{}")) } as Asked;
    asked.push(q);
    return Response.json(answer(q));
  });
  return asked;
}

const keys = () =>
  [...document.querySelectorAll("[data-card] .list-row-open")].map((el) => el.getAttribute("aria-label"));
const card = (key: string) => screen.getByRole("button", { name: key }).closest("[data-card]") as HTMLElement;
const toolbar = () => screen.getByLabelText("Search and filters");
const nextPage = async () => {
  const pager = screen.getByRole("navigation", { name: "Memories pages" });
  await userEvent.click(within(pager).getByRole("button", { name: /next/i }));
};

const membership: MyNamespaceEntry = {
  namespace: TEAM,
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: [TEAM, HOME],
};

describe("Memories with private notes", () => {
  beforeEach(() => {
    localStorage.clear();
    unread = false;
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [membership, { ...membership, namespace: HOME, role: "admin" }],
      identity: { org: "dev", namespace: TEAM, agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
    history.replaceState(null, "", "/");
  });

  // Fails when a note is a row of the team: out of its date, in the team's count, or taken by
  // a bulk action.
  it("merged, counted, not exported", async () => {
    serve([row("team_new", 0), row("team_old", 20)], [note("my_note", 10)]);
    render(<Recent />);
    await screen.findByText("my_note");
    expect(keys()).toEqual(["team_new", "my_note", "team_old"]);
    expect(within(toolbar()).getByText("2 memories, 1 private to you")).toBeInTheDocument();
    expect(within(card("my_note")).getByText("Private")).toBeInTheDocument();
    expect(within(card("team_new")).queryByText("Private")).toBeNull();

    expect(within(card("my_note")).queryByRole("checkbox")).toBeNull();
    await userEvent.click(await screen.findByRole("checkbox", { name: "Select team_new" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all 2 on this page" }));
    expect(within(toolbar()).getByText("2 selected. Private notes are not included.")).toBeInTheDocument();

    // While rows are ticked, a press on the note opens it, in the namespace that holds it.
    await userEvent.click(screen.getByRole("button", { name: "my_note" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "my_note",
      inspectedScope: { namespace: HOME, exact: true },
    });
  });

  it("an old private note is on the page of its date", async () => {
    // Page 1 holds the rows of minutes 0 to 490.
    const asked = serve(many(60), [note("my_note", 555)]);
    render(<Recent />);
    await waitFor(() => expect(keys()).toHaveLength(50));
    expect(keys()).not.toContain("my_note");
    await nextPage();
    await screen.findByText("my_note");
    expect(keys().slice(5, 8)).toEqual(["team_55", "my_note", "team_56"]);
    // A page is read with the next page's first row, and page 2 needs no other read.
    expect(asked.filter((q) => q.op === "memory.list").map((q) => [q.offset ?? 0, q.limit])).toEqual([
      [0, 51],
      [50, 51],
    ]);

    // A write of the note goes to another namespace: its page reads the first page's notes again.
    useStore.getState().bumpMemoriesVersion();
    await waitFor(() =>
      expect(asked.filter((q) => q.op === "memory.list" && q.limit === 1 && !q.offset)).toHaveLength(1),
    );
  });

  // The second server caps a page at 100 rows, as it does for a viewer: no row past the page.
  it.each([
    ["50", 495, 1000],
    ["100", 995, 100],
  ])("a note between two pages is on one of them (%s a page)", async (size, minutes, cap) => {
    localStorage.setItem("loom_page_size_memories_v1", size);
    serve(many(120), [note("my_note", minutes)], cap);
    render(<Recent />);
    await waitFor(() => expect(keys()).toHaveLength(Number(size) + 1));
    expect(keys().at(-1)).toBe("my_note");
    await nextPage();
    await waitFor(() => expect(keys()).toContain(`team_${size}`));
    expect(keys()).not.toContain("my_note");
  });

  it("no count for a teammate", async () => {
    serve(many(3), []);
    render(<Recent />);
    await screen.findByText("team_0");
    expect(within(toolbar()).getByText("1–3 of 3")).toBeInTheDocument();
    expect(screen.queryByText(/private/i)).toBeNull();
  });

  it("keeps the notes on screen and says so when a later read cannot tell", async () => {
    serve(many(2), [note("my_note", 5)]);
    render(<Recent />);
    await screen.findByText("my_note");
    unread = true;
    useStore.getState().bumpMemoriesVersion();
    expect(await screen.findByText("Your private notes could not be read just now.")).toBeInTheDocument();
    expect(keys()).toEqual(["team_0", "my_note", "team_1"]);
  });

  it("reads the notes past the 50 of a first page when asked", async () => {
    const asked = serve(
      many(2),
      Array.from({ length: 60 }, (_, i) => note(`note_${i}`, 100 + i)),
    );
    render(<Recent />);
    await waitFor(() => expect(keys()).toHaveLength(52));
    expect(within(toolbar()).getByText("2 memories, 60 private to you")).toBeInTheDocument();
    const all = screen.getByRole("button", { name: "Show all your private notes" });
    await userEvent.click(all);
    await screen.findByText("note_59");
    expect(all).not.toBeInTheDocument();
    expect(asked.find((q) => q.private_to)).toMatchObject({ namespace: HOME, private_to: TEAM });
  });

  it("a search ranks the notes among the team's hits and counts them apart", async () => {
    serve([row("team_a", 0), row("team_b", 10)], [note("my_note", 20)]);
    render(<Recent />);
    await screen.findByText("my_note");
    // No row holds the words, so the ranked search alone answers: 0.8, 0.6 and 0.4.
    await userEvent.type(screen.getByLabelText("Search memories"), "elsewhere");
    await screen.findByText("2 matches, 1 private to you");
    expect(keys()).toEqual(["team_a", "my_note", "team_b"]);
  });
});
