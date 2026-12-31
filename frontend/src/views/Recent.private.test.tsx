import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toastErrorLine: vi.fn(),
}));
import type { MemoryListEntry, MyNamespaceEntry, WhoAmI } from "../api";
import { toastErrorLine } from "../components/Toast";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// A person's own private notes about a team, which the server answers beside the first page
// of the team's rows: each stands at its date on one page, and the team's counts and the bulk
// actions leave them out. The real client reads a server that pages as memory.list does.

// A case waits up to 15 s for the rows past the first screen (`mounted`): more than the 5 s
// a test has by default.
vi.setConfig({ testTimeout: 30_000 });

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
  known_version?: string;
}

/** A server that could not read the notes, once set. */
let unread = false;
/** A server that finds no strong match among the team's rows, once set. */
let abstain = false;
/** The calls the server fails, at once or when the promise says. */
let fails: (q: Asked) => boolean | Promise<boolean> = () => false;
/** What a page of the person's own namespace says of its version, and what it waits for. */
let home: { version?: string; ready: Promise<void> };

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
        abstain,
      };
    }
    if (q.op !== "memory.list") return {};
    const holds = (e: MemoryListEntry) => !q.contains || String(e.value).includes(q.contains);
    const rows = (q.namespace === HOME ? notes : team).filter(holds);
    const own = q.namespace === TEAM && !q.offset ? notes.filter(holds) : [];
    const offset = q.offset ?? 0;
    const unchanged = q.known_version === "1";
    const page = unchanged ? [] : rows.slice(offset, offset + Math.min(q.limit, pageCap));
    return {
      entries: page,
      unchanged,
      rows_read: page.length,
      total: rows.length,
      today: 0,
      truncated: offset + page.length < rows.length,
      namespace_version: q.namespace === HOME ? home.version : "1",
      ...(unread ? { degraded: ["memory.list: private_notes_unread (timeout)"] } : {}),
      ...(own.length > 0 && !unread
        ? { private_entries: own.slice(0, 50), private_total: own.length, private_namespace: HOME }
        : {}),
    };
  };
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const q = { op: url.replace("/v1/", ""), ...JSON.parse(String(init?.body ?? "{}")) } as Asked;
    asked.push(q);
    if (q.namespace === HOME) await home.ready;
    if (await fails(q)) return Response.json({ detail: { code: "INTERNAL_ERROR" } }, { status: 500 });
    return Response.json(answer(q));
  });
  return asked;
}

const UNREAD = "Your private notes could not be read just now.";
const keys = () =>
  [...document.querySelectorAll("[data-card] .list-row-open")].map((el) => el.getAttribute("aria-label"));
/** The page with `rows` rows on it. It mounts its first twelve at once and the rest in a
 *  transition, which a loaded host does not finish inside the 3 s a wait has by default. */
const mounted = (rows: number) => waitFor(() => expect(keys()).toHaveLength(rows), { timeout: 15_000 });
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
    unread = abstain = false;
    fails = () => false;
    home = { version: "1", ready: Promise.resolve() };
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
    vi.useRealTimers();
    cleanup();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
    history.replaceState(null, "", "/");
  });

  // Fails when a note is a row of the team: out of its date, in the team's count, or taken by
  // a bulk action.
  it("merged at its date, counted apart, left out of the bulk selection", async () => {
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
    await mounted(50);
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
    await mounted(Number(size) + 1);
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
    expect(await screen.findByText(UNREAD)).toBeInTheDocument();
    expect(keys()).toEqual(["team_0", "my_note", "team_1"]);
  });

  // Fails when a refresh that failed after a write leaves the note on screen as if it were
  // today's, or when nothing asks for the notes again.
  it("says so when a later page could not read the notes again, and asks at the next refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const notes = [note("my_note", 555)];
    serve(many(60), notes);
    render(<Recent />);
    await mounted(50);
    await nextPage();
    await screen.findByText("my_note");

    notes.length = 0;
    fails = (q) => q.limit === 1;
    useStore.getState().bumpMemoriesVersion();
    expect(await screen.findByText(UNREAD)).toBeInTheDocument();
    expect(keys()).toContain("my_note");

    fails = () => false;
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(keys()).not.toContain("my_note"));
    expect(screen.queryByText(UNREAD)).toBeNull();
  });

  // Fails when a page whose first read failed comes back at a refresh without its notes.
  it("shows a later page's note once a refresh reads the page that failed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    serve(many(60), [note("new_note", 5), note("my_note", 555)]);
    render(<Recent />);
    await screen.findByText("new_note");
    fails = (q) => q.offset === 50;
    await nextPage();
    await screen.findByRole("button", { name: "Retry" });
    expect(keys()).toEqual([]);

    fails = () => false;
    await vi.advanceTimersByTimeAsync(8000);
    await screen.findByText("my_note");
    expect(keys()).not.toContain("new_note");
    expect(within(toolbar()).getByText("60 memories, 2 private to you")).toBeInTheDocument();
  });

  // Fails when only a team row takes the error of a failed first read away.
  it("shows the notes of a team with no memories once a refresh reads the page that failed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    serve([], [note("my_note", 5)]);
    fails = (q) => q.op === "memory.list";
    render(<Recent />);
    await screen.findByRole("button", { name: "Retry" });

    fails = () => false;
    await vi.advanceTimersByTimeAsync(8000);
    expect(await screen.findByText("my_note")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

    // A write's read fails after a refresh answered: the next refresh still brings the rows.
    let answer = (_failed: boolean) => {};
    const late = new Promise<boolean>((resolve) => (answer = resolve));
    fails = (q) => !q.known_version && late;
    useStore.getState().bumpMemoriesVersion();
    await vi.advanceTimersByTimeAsync(100);
    fails = () => false;
    await vi.advanceTimersByTimeAsync(8000);
    answer(true);
    await screen.findByRole("button", { name: "Retry" });
    expect(keys()).toEqual([]);
    await vi.advanceTimersByTimeAsync(8000);
    expect(await screen.findByText("my_note")).toBeInTheDocument();
  });

  // A page of 100 from a server that caps it there is read with the next page's row after it.
  it("reads the page again at the next refresh when one failed at its last read", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    localStorage.setItem("loom_page_size_memories_v1", "100");
    serve(many(120), [note("my_note", 5)], 100);
    fails = (q) => q.op === "memory.list";
    render(<Recent />);
    await screen.findByRole("button", { name: "Retry" });

    fails = (q) => q.limit === 1;
    await vi.advanceTimersByTimeAsync(8000);
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    fails = () => false;
    await vi.advanceTimersByTimeAsync(8000);
    expect(await screen.findByText("my_note")).toBeInTheDocument();
  });

  it("says nothing of a read of the notes that failed after a later one answered", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const notes = [note("my_note", 555)];
    const asked = serve(many(60), notes);
    render(<Recent />);
    await mounted(50);
    await nextPage();
    await screen.findByText("my_note");

    let answer = (_failed: boolean) => {};
    const first = new Promise<boolean>((resolve) => (answer = resolve));
    fails = (q) => q.limit === 1 && first;
    notes[0] = note("my_note", 555, { value: "the new text", version_text: "2" });
    useStore.getState().bumpMemoriesVersion();
    await waitFor(() => expect(asked.filter((q) => q.limit === 1)).toHaveLength(1));
    fails = () => false;
    await vi.advanceTimersByTimeAsync(8000);
    await screen.findByText("the new text");

    answer(true);
    await vi.advanceTimersByTimeAsync(100);
    expect(screen.queryByText(UNREAD)).toBeNull();
  });

  const SIXTY = Array.from({ length: 60 }, (_, i) => note(`note_${i}`, 100 + i));

  it("reads the notes past the 50 of a first page when asked", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const notes = [...SIXTY];
    const asked = serve(many(2), notes);
    render(<Recent />);
    await mounted(52);
    expect(within(toolbar()).getByText("2 memories, 60 private to you")).toBeInTheDocument();
    const all = screen.getByRole("button", { name: "Show all your private notes" });
    await userEvent.click(all);
    await screen.findByText("note_59");
    expect(all).not.toBeInTheDocument();
    expect(asked.find((q) => q.private_to)).toMatchObject({ namespace: HOME, private_to: TEAM });
    // The button left with the focus, which the list's heading takes.
    expect(document.getElementById("memories-list-top")).toHaveFocus();

    // A read that cannot tell, and the next one that can, leave them all and read none again.
    unread = true;
    await vi.advanceTimersByTimeAsync(8000);
    await screen.findByText(UNREAD);
    unread = false;
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(screen.queryByText(UNREAD)).toBeNull());
    expect(screen.getByText("note_59")).toBeInTheDocument();
    // The page filters them by agent itself.
    await userEvent.type(screen.getByLabelText("Search memories"), "agent:bot");
    expect(await within(toolbar()).findByText("2 matches, 60 private to you")).toBeInTheDocument();
    expect(asked.filter((q) => q.private_to)).toHaveLength(1);

    // A write here may be of a note past the 50, which no first page tells of.
    notes[55] = note("note_55", 155, { value: "the new text", version_text: "2" });
    useStore.getState().bumpMemoriesVersion();
    expect(await screen.findByText("the new text")).toBeInTheDocument();
  });

  it("says that it reads the notes, and that a read stopped before their end", async () => {
    let answer = () => {};
    // A page without its version cannot show that the notes held still.
    home = { ready: new Promise((resolve) => (answer = resolve)) };
    serve(many(2), SIXTY);
    render(<Recent />);
    const all = await screen.findByRole("button", { name: "Show all your private notes" });
    await mounted(52);
    await userEvent.click(all);
    expect(all).toHaveAttribute("aria-busy", "true");
    answer();
    await waitFor(() => expect(toastErrorLine).toHaveBeenCalledWith("Not all of your private notes were read.", null));
    await waitFor(() => expect(all).not.toHaveAttribute("aria-busy"));
    expect(all).toHaveFocus();
    expect(keys()).toHaveLength(52);

    home.version = "1";
    await userEvent.click(all);
    expect(await screen.findByText("note_59")).toBeInTheDocument();

    // After a write, a read stopped before the end leaves no note that may have changed.
    home.version = undefined;
    useStore.getState().bumpMemoriesVersion();
    await screen.findByRole("button", { name: "Show all your private notes" });
    expect(keys()).toHaveLength(52);
  });

  // The server filters no note by agent: those past the first 50 may be another agent's.
  it("counts the notes it holds under a filter the page applies itself", async () => {
    serve(many(2), SIXTY);
    render(<Recent />);
    await mounted(52);
    await userEvent.type(screen.getByLabelText("Search memories"), "agent:bot");
    expect(await within(toolbar()).findByText("2 matches, 50 private to you")).toBeInTheDocument();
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

  // The verdict is the server's on the team's rows: a note that matches, by rank or by its
  // words, does not make them real matches.
  it.each(["elsewhere", "my_note"])("keeps the team's weak matches weak beside a note (%s)", async (words) => {
    abstain = true;
    serve([row("team_a", 0), row("team_b", 10)], [note("my_note", 20)]);
    render(<Recent />);
    await screen.findByText("my_note");
    await userEvent.type(screen.getByLabelText("Search memories"), words);
    await screen.findByText("0 matches · 2 nearest, 1 private to you");
    expect(screen.getByText(/Low confidence/).parentElement).toHaveTextContent(
      `No strong match for "${words}" in team: the memories not marked Private are best-effort results`,
    );
  });

  it("calls no note weak when the team has no match at all", async () => {
    abstain = true;
    serve([], [note("my_note", 20)]);
    render(<Recent />);
    await screen.findByText("my_note");
    await userEvent.type(screen.getByLabelText("Search memories"), "elsewhere");
    await screen.findByText("0 matches, 1 private to you");
    expect(screen.queryByText(/Low confidence/)).toBeNull();
  });
});
