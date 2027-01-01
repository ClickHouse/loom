import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { RunListOptions, RunListPage, RunRow } from "../api";
import { useStore } from "../lib/state";
import { EMPTY_WHY, FOLD_UNREAD, Runs } from "./Runs";

// Under 769 px Click UI's Table stacks seven label/value pairs per run (~240 px each);
// there the runs are list rows of two lines: the goal and its status, then agent ·
// started · took. Grouped by session, each session is a heading over its runs.

const listRunsPage = vi.fn<(id: unknown, opts?: RunListOptions) => Promise<RunListPage>>();
const getRun = vi.fn(async () => ({
  found: false,
  run: null,
  recalled: -1,
  recalled_keys: [],
  over_budget: [],
  unpriced_turns: 0,
  elapsed_seconds: 0,
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listRunsPage: (id: unknown, opts?: RunListOptions) => listRunsPage(id, opts),
    getRun: () => getRun(),
    getRunReliance: vi.fn(async () => ({ found: true, items: [], truncated: false })),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});

const run = (run_id: string, goal: string, session_id: string, over: Partial<RunRow> = {}): RunRow => ({
  run_id,
  agent: "claude-code",
  user_id: "-",
  session_id,
  goal,
  user_request: "",
  expected_outcome: "",
  environment: "",
  model: "",
  consumer: "",
  status: "completed",
  started_at: new Date(Date.now() - 3 * 3600_000).toISOString(),
  completed_at: "",
  duration_ms: 42_000,
  final_response: "",
  confidence: 1,
  memories_used: ["a"],
  memories_written: [],
  metadata: {},
  budget_usd: 0,
  budget_seconds: 0,
  grade: "",
  grade_source: "",
  grade_reason: "",
  graded_at: "",
  ...over,
});

function phoneWidth() {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(max-width: 639px)" || query === "(max-width: 768px)",
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

describe("Runs rows", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    // The open run is in the address: a run the test before left open would open here.
    window.history.replaceState(null, "", "/runs?runs_tab=history");
    useStore.setState({
      authed: true,
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      view: "runs",
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    useStore.setState({ identity: null });
  });

  it("are two-line list rows on a phone, not a table", async () => {
    phoneWidth();
    listRunsPage.mockResolvedValue({
      runs: [run("r-1", "fix the thing", "s-1", { status: "failed" }), run("r-2", "ship it", "s-1")],
      total: 2,
      paged: true,
    });
    render(<Runs />);
    const open = await screen.findByRole("button", { name: "fix the thing" });
    expect(screen.queryByRole("table")).toBeNull();
    const row = open.closest(".list-row") as HTMLElement;
    expect(row).not.toBeNull();
    expect(within(row).getByText("Failed")).toBeInTheDocument();
    expect(row).toHaveTextContent("claude-code");
    expect(row).toHaveTextContent("3h ago");
    expect(row).toHaveTextContent("42s");
    // One tab stop for the list.
    const opens = document.querySelectorAll<HTMLElement>("[data-row-open]");
    expect([...opens].map((el) => el.tabIndex)).toEqual([0, -1]);
    fireEvent.click(open);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("offers the sort as a select under 769 px, where there are no column headers", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(max-width: 768px)",
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    listRunsPage.mockResolvedValue({ runs: [run("r-1", "fix the thing", "s-1")], total: 1, paged: true });
    render(<Runs />);
    await screen.findByRole("button", { name: "fix the thing" });
    await userEvent.click(screen.getByRole("button", { name: /^Sort runs / }));
    // Click UI's Select items carry no option role; they are addressed by value.
    const item = await waitFor(() => {
      const el = document.querySelector<HTMLElement>('[cui-select-item][data-value="duration_desc"]');
      expect(el).toHaveTextContent("Longest first");
      return el as HTMLElement;
    });
    await userEvent.click(item);
    await waitFor(() => expect(listRunsPage.mock.calls.at(-1)?.[1]).toMatchObject({ orderBy: "duration_desc" }));
  });

  // On a phone under a touch pointer the two toggles and the sort fold into one View menu
  // beside the filters, so the first run starts inside the chrome budget.
  it("folds the sort, the grouping and the hidden runs into one View menu on a phone", async () => {
    phoneWidth();
    listRunsPage.mockResolvedValue({ runs: [run("r-1", "fix the thing", "s-1")], total: 1, paged: true });
    render(<Runs />);
    await screen.findByRole("button", { name: "fix the thing" });
    expect(screen.queryByRole("checkbox", { name: "Group by session" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Sort runs / })).toBeNull();
    const view = screen.getByRole("button", { name: "View" });
    await userEvent.click(view);
    const menu = await screen.findByRole("menu", { name: "View" });
    expect(within(menu).getByRole("menuitemradio", { name: "Newest first" })).toHaveAttribute("aria-checked", "true");
    expect(within(menu).getByRole("menuitemcheckbox", { name: "Group by session" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    await userEvent.click(within(menu).getByRole("menuitemradio", { name: "Longest first" }));
    await waitFor(() => expect(listRunsPage.mock.calls.at(-1)?.[1]).toMatchObject({ orderBy: "duration_desc" }));
    await userEvent.click(screen.getByRole("button", { name: "View" }));
    await userEvent.click(await screen.findByRole("menuitemcheckbox", { name: "Show hidden runs" }));
    await waitFor(() => expect(listRunsPage.mock.calls.at(-1)?.[1]).toMatchObject({ memoryActivity: "" }));
    await userEvent.click(screen.getByRole("button", { name: "View" }));
    await userEvent.click(await screen.findByRole("menuitemcheckbox", { name: "Group by session" }));
    expect(await screen.findByRole("heading", { level: 2, name: "s-1" })).toBeInTheDocument();
  });

  // A coding plugin withholds the goal of a session while it is off the record and marks the
  // run; it used and wrote nothing, and is drawn as neither hollow nor folded.
  it("off-the-record run shows the badge and withheld goal", async () => {
    const off = run("r-off", "(off the record)", "s-1", {
      memories_used: [],
      metadata: { off_record: true, off_record_spans: 1 },
    });
    listRunsPage.mockResolvedValue({ runs: [off], total: 1, paged: true });
    render(<Runs />);
    const goal = await screen.findByRole("button", { name: "Goal withheld: off the record" });
    expect(goal).not.toHaveClass("text-text-muted");
    const row = goal.closest("tr") as HTMLElement;
    expect(within(row).getByText("Off the record")).toBeInTheDocument();
    expect(within(row).getByText("r-off")).toBeInTheDocument();
    expect(within(row).queryByText("no reported memory use or writes")).toBeNull();
    cleanup();

    phoneWidth();
    render(<Runs />);
    const open = await screen.findByRole("button", { name: "Goal withheld: off the record" });
    expect(open).toHaveClass("text-text");
    expect(within(open.closest(".list-row") as HTMLElement).getByText("Off the record")).toBeInTheDocument();
  });

  it("Wrote shows auto memory count", async () => {
    // What the run wrote under its id, and what its agent saved to the client's own memory
    // beside it; none saved there, or not known, shows the first figure alone.
    const counts = (client: string, native: number | null) => ({
      store_writes: { client, loom: 3, native, harness: 0, owner: "person:0" },
    });
    const written = ["a", "b", "c"];
    listRunsPage.mockResolvedValue({
      runs: [
        run("r-1", "claude", "s-1", { memories_written: written, metadata: counts("claude-code", 1) }),
        run("r-2", "codex", "s-2", { memories_written: written, metadata: counts("codex", 1) }),
        run("r-3", "none", "s-3", { memories_written: written, metadata: counts("claude-code", 0) }),
        run("r-4", "unknown", "s-4", { memories_written: written, metadata: counts("codex", null) }),
      ],
      total: 4,
      paged: true,
    });
    render(<Runs />);
    const wrote = async (goal: string) => {
      const row = (await screen.findByRole("button", { name: goal })).closest("tr") as HTMLElement;
      // The figure, after the column name Click UI's cell also holds for a stacked table.
      return [...within(row).getAllByRole("cell")[5].querySelectorAll(".tabular-nums")].at(-1);
    };
    expect(await wrote("claude")).toHaveTextContent(/^3 · auto memory 1$/);
    expect(await wrote("codex")).toHaveTextContent(/^3 · Codex memories 1$/);
    expect(await wrote("none")).toHaveTextContent(/^3$/);
    expect(await wrote("unknown")).toHaveTextContent(/^3$/);
  });

  // Fails when an open run reads as having used nothing, or its lists count in its
  // session's sums: its close names what it used and counts what it wrote.
  it("draws no figure for an open run and leaves it out of its session's sums", async () => {
    listRunsPage.mockResolvedValue({
      runs: [
        run("r-1", "open", "s-1", { status: "active", memories_used: ["x"], memories_written: ["y"] }),
        run("r-2", "closed", "s-1", { memories_used: ["a", "b"], memories_written: ["w"] }),
      ],
      total: 2,
      paged: true,
    });
    render(<Runs />);
    const row = (await screen.findByRole("button", { name: "open" })).closest("tr") as HTMLElement;
    expect(within(row).getAllByRole("cell")[4]).toHaveTextContent(/—$/);
    fireEvent.click(screen.getByRole("checkbox", { name: "Group by session" }));
    expect(await screen.findByText(/^2 runs · 2 used · 1 written/)).toBeInTheDocument();
  });

  // Fails when a page whose stored key lists the server answered unread draws them as empty:
  // Used and Wrote as 0, each closed run dimmed as reporting no memory use, and the
  // session's sums as 0.
  it("draws unread lists as unread, not as runs that used and wrote nothing", async () => {
    listRunsPage.mockResolvedValue({
      runs: [
        run("r-1", "first", "s-1", { memories_used: [], memories_written: [] }),
        run("r-2", "second", "s-1", { memories_used: [], memories_written: [] }),
      ],
      total: 2,
      paged: true,
      listsUnread: true,
    });
    render(<Runs />);
    const open = await screen.findByRole("button", { name: "first" });
    const row = open.closest("tr") as HTMLElement;
    const cells = within(row).getAllByRole("cell");
    expect(cells[4]).toHaveTextContent(/—$/);
    expect([...cells[5].querySelectorAll(".tabular-nums")].at(-1)).toHaveTextContent(/^—$/);
    expect(row).not.toHaveTextContent("no reported memory use or writes");
    expect(row).toHaveTextContent("r-1");
    expect(open).not.toHaveClass("text-text-muted");
    fireEvent.click(screen.getByRole("checkbox", { name: "Group by session" }));
    const caption = await screen.findByText(/^2 runs · /);
    expect(caption.textContent).not.toMatch(/used|written/);
  });

  // Fails when a run opened from a page whose stored key lists the server answered unread
  // draws the row's empty lists as the run's: "none reported" before run.get answers, and
  // still once it fails, as it does while ClickHouse lags behind Postgres.
  it("opens a run of an unread page with its lists unread, not as reporting none", async () => {
    let fail: (e: Error) => void = () => {};
    getRun.mockImplementationOnce(
      () =>
        new Promise<never>((_, reject) => {
          fail = reject;
        }),
    );
    listRunsPage.mockResolvedValue({
      runs: [run("r-1", "first", "s-1", { memories_used: [], memories_written: [] })],
      total: 1,
      paged: true,
      listsUnread: true,
    });
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "first" }));
    const dialog = await screen.findByRole("dialog");
    const drawnUnread = () => {
      expect(within(dialog).getByText("Memories the agent used")).toBeInTheDocument();
      expect(within(dialog).queryByText(EMPTY_WHY.used)).toBeNull();
      expect(within(dialog).queryByText(EMPTY_WHY.written)).toBeNull();
      const unread = within(dialog)
        .getAllByRole("note")
        .filter((note) => note.textContent === "—");
      expect(unread).toHaveLength(2);
    };
    drawnUnread();
    act(() => fail(new Error("ClickHouse is behind")));
    expect(await within(dialog).findByText(/Couldn't load the replay/)).toBeInTheDocument();
    drawnUnread();
  });

  // Fails when the default, folded page that the server answered with its lists unread, and
  // so perhaps with closed runs folded away, says its hidden runs used no memory: while
  // ClickHouse lags the server cannot tell which of them did.
  it("says a folded page whose lists were not read may hide closed runs, not that they used none", async () => {
    listRunsPage.mockImplementation(async (_id, opts) =>
      opts?.memoryActivity === "with"
        ? { runs: [], total: 0, paged: true, listsUnread: true }
        : { runs: [run("r-1", "first", "s-1")], total: 1, paged: true },
    );
    render(<Runs />);
    expect(await screen.findByText("Memory use not read for this page")).toBeInTheDocument();
    expect(screen.queryByText("No runs with reported memory use or writes")).toBeNull();
    expect(screen.queryByText(/A hidden run saved no memories/)).toBeNull();
    expect(screen.queryByText("No runs yet")).toBeNull();
    expect(screen.getByText(/so closed runs may not be shown/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show hidden runs" }));
    expect(await screen.findByRole("button", { name: "first" })).toBeInTheDocument();
  });

  // Fails when a folded page whose lists were not read lists the runs it kept (an active
  // one) as if they were all, with nothing saying closed runs may be left out.
  it("says over a folded page whose lists were not read that closed runs may not be shown", async () => {
    listRunsPage.mockImplementation(async (_id, opts) =>
      opts?.memoryActivity === "with"
        ? { runs: [run("r-1", "still going", "s-1", { status: "active" })], total: 1, paged: true, listsUnread: true }
        : {
            runs: [run("r-1", "still going", "s-1", { status: "active" }), run("r-2", "closed one", "s-1")],
            total: 2,
            paged: true,
          },
    );
    render(<Runs />);
    await screen.findByRole("button", { name: "still going" });
    expect(screen.getByText(FOLD_UNREAD).closest('[role="status"]')).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show hidden runs" }));
    expect(await screen.findByRole("button", { name: "closed one" })).toBeInTheDocument();
    expect(screen.queryByText(FOLD_UNREAD)).toBeNull();
  });

  // Fails when a search over a folded page whose lists were not read says no run with
  // reported memory use or writes matches it: a closed run that did may be left out.
  it("says a search over a folded page whose lists were not read may miss closed runs", async () => {
    listRunsPage.mockImplementation(async (_id, opts) => {
      const closed = run("r-2", "closed lane", "s-1");
      if (opts?.memoryActivity !== "with") return { runs: [closed], total: 1, paged: true };
      return opts.q
        ? { runs: [], total: 0, paged: true, listsUnread: true }
        : { runs: [run("r-1", "still going", "s-1", { status: "active" })], total: 1, paged: true, listsUnread: true };
    });
    render(<Runs />);
    await screen.findByRole("button", { name: "still going" });
    fireEvent.change(screen.getByRole("textbox", { name: "Search runs" }), { target: { value: "lane" } });
    await waitFor(() => expect(screen.queryByRole("button", { name: "still going" })).toBeNull());
    expect(screen.getByText(FOLD_UNREAD)).toBeInTheDocument();
    expect(screen.queryByText(/No runs with reported memory use or writes match/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show hidden runs" }));
    expect(await screen.findByRole("button", { name: "closed lane" })).toBeInTheDocument();
  });

  // Fails when the notice takes the filtered state's place and its actions with it: a
  // search that found nothing keeps Clear filters, and a request-like one the way to look
  // for the request.
  it("keeps the filtered state's actions beside the notice of a folded search not read", async () => {
    listRunsPage.mockImplementation(async (_id, opts) => {
      if (opts?.memoryActivity !== "with") return { runs: [run("r-2", "closed lane", "s-1")], total: 1, paged: true };
      return opts.q
        ? { runs: [], total: 0, paged: true, listsUnread: true }
        : { runs: [run("r-1", "still going", "s-1", { status: "active" })], total: 1, paged: true };
    });
    render(<Runs />);
    await screen.findByRole("button", { name: "still going" });
    fireEvent.change(screen.getByRole("textbox", { name: "Search runs" }), { target: { value: "req-7f3a" } });
    await waitFor(() => expect(screen.queryByRole("button", { name: "still going" })).toBeNull());
    expect(screen.getByText(FOLD_UNREAD)).toBeInTheDocument();
    // The filtered row says what is on screen, not that no run matches.
    expect((await screen.findByText(/^Nothing shown for/)).closest('[role="status"]')).toHaveTextContent(
      "Nothing shown for req-7f3a",
    );
    expect(screen.getByRole("button", { name: "Look for a request with this id" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show hidden runs" })).toBeInTheDocument();
    // Clear filters clears the search and the fold, as from the filtered row.
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByRole("button", { name: "closed lane" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Search runs" })).toHaveValue("");
    expect(screen.queryByText(FOLD_UNREAD)).toBeNull();
  });

  // Fails when a search that empties a folded page whose lists were also unread keeps the
  // notice mounted, so its unchanged status line tells a screen reader nothing of the empty
  // answer, or when it mounts again while the search's read is in flight: it mounts again
  // once, beside the filtered row, when the empty answer replaces the rows.
  it("says the notice anew, once, when a search empties a folded page whose lists were also unread", async () => {
    let answer: (page: RunListPage) => void = () => {};
    listRunsPage.mockImplementation(async (_id, opts) => {
      if (opts?.memoryActivity !== "with") return { runs: [run("r-2", "closed lane", "s-1")], total: 1, paged: true };
      if (opts.q)
        return new Promise<RunListPage>((resolve) => {
          answer = resolve;
        });
      return {
        runs: [run("r-1", "still going", "s-1", { status: "active" })],
        total: 1,
        paged: true,
        listsUnread: true,
      };
    });
    render(<Runs />);
    await screen.findByRole("button", { name: "still going" });
    const over = screen.getByText(FOLD_UNREAD).closest('[role="status"]');
    expect(over).not.toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "Search runs" }), { target: { value: "lane" } });
    await waitFor(() => expect(listRunsPage.mock.calls.at(-1)?.[1]?.q).toBe("lane"));
    expect(over?.isConnected).toBe(true);
    await act(async () => answer({ runs: [], total: 0, paged: true, listsUnread: true }));
    await waitFor(() => expect(over?.isConnected).toBe(false));
    const beside = (await screen.findByText(FOLD_UNREAD)).closest('[role="status"]');
    expect(beside).not.toBeNull();
    expect(beside).not.toBe(over);
    expect(screen.getByText(/^Nothing shown for/).closest('[role="status"]')).toHaveTextContent(
      "Nothing shown for lane",
    );
  });

  // The filtered state of a folded search whose lists were not read, with the notice beside
  // it; every read after it is held while `held()` says so.
  async function filteredUnread(held: () => boolean) {
    listRunsPage.mockImplementation(async (_id, opts) => {
      if (held()) return new Promise<RunListPage>(() => {});
      if (opts?.memoryActivity !== "with") return { runs: [run("r-2", "closed lane", "s-1")], total: 1, paged: true };
      return opts.q
        ? { runs: [], total: 0, paged: true, listsUnread: true }
        : { runs: [run("r-1", "still going", "s-1", { status: "active" })], total: 1, paged: true, listsUnread: true };
    });
    render(<Runs />);
    await screen.findByRole("button", { name: "still going" });
    fireEvent.change(screen.getByRole("textbox", { name: "Search runs" }), { target: { value: "lane" } });
    await screen.findByText(/^Nothing shown for/);
    const beside = screen.getByText(FOLD_UNREAD).closest('[role="status"]');
    expect(beside).not.toBeNull();
    return beside;
  }

  // Fails when another search from the filtered state mounts the notice again while its read
  // is in flight: the page on screen has not changed, and the notice would be said again.
  it("keeps the notice beside the filtered row while another search's read is in flight", async () => {
    let held = false;
    const beside = await filteredUnread(() => held);
    held = true;
    fireEvent.change(screen.getByRole("textbox", { name: "Search runs" }), { target: { value: "lanes" } });
    await waitFor(() => expect(listRunsPage.mock.calls.at(-1)?.[1]?.q).toBe("lanes"));
    expect(beside?.isConnected).toBe(true);
  });

  // Fails when Show hidden runs, from the filtered state, mounts the notice again while the
  // unfolded read is in flight: right after the reader asked to see them, it would say
  // again that closed runs may not be shown.
  it("keeps the notice beside the filtered row while Show hidden runs reads", async () => {
    let held = false;
    const beside = await filteredUnread(() => held);
    held = true;
    fireEvent.click(screen.getByRole("button", { name: "Show hidden runs" }));
    await waitFor(() => expect(listRunsPage.mock.calls.at(-1)?.[1]?.memoryActivity).not.toBe("with"));
    expect(beside?.isConnected).toBe(true);
  });

  // Fails when the notice follows the toggle rather than the page on screen: folding again
  // from an unfolded page whose lists were not read would say closed runs may not be shown
  // over a list that shows them, until the folded read answers.
  it("says nothing of the fold over a page read unfolded while the folded read is in flight", async () => {
    listRunsPage.mockImplementation(async (_id, opts) =>
      opts?.memoryActivity === "with"
        ? { runs: [run("r-1", "still going", "s-1", { status: "active" })], total: 1, paged: true }
        : {
            runs: [run("r-1", "still going", "s-1", { status: "active" }), run("r-2", "closed one", "s-1")],
            total: 2,
            paged: true,
            listsUnread: true,
          },
    );
    render(<Runs />);
    await screen.findByRole("button", { name: "still going" });
    fireEvent.click(screen.getByText("Show runs with no reported memory use or writes"));
    expect(await screen.findByRole("button", { name: "closed one" })).toBeInTheDocument();
    listRunsPage.mockReturnValue(new Promise(() => {}));
    fireEvent.click(screen.getByText("Show runs with no reported memory use or writes"));
    await waitFor(() => expect(listRunsPage.mock.calls.at(-1)?.[1]?.memoryActivity).toBe("with"));
    expect(screen.getByRole("button", { name: "closed one" })).toBeInTheDocument();
    expect(screen.queryByText(FOLD_UNREAD)).toBeNull();
  });

  it("put each session under its own heading when grouped", async () => {
    listRunsPage.mockResolvedValue({
      runs: [run("r-1", "first", "s-1"), run("r-2", "second", "s-2"), run("r-3", "third", "s-1")],
      total: 3,
      paged: true,
    });
    render(<Runs />);
    await screen.findByRole("button", { name: "first" });
    fireEvent.click(screen.getByRole("checkbox", { name: "Group by session" }));
    const headings = await screen.findAllByRole("heading", { level: 2 });
    expect(headings.map((h) => h.textContent)).toEqual(["s-1", "s-2"]);
    expect(screen.getByText(/^2 runs · 2 used/)).toBeInTheDocument();
  });
});
