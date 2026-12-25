import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type RunGetResponse, type RunRelianceResponse, type RunRow } from "../api";
import { useStore } from "../lib/state";
import { must } from "../test/must";
import { EMPTY_WHY, RUNS_FIELDS, Runs, hasNoMemoryActivity } from "./Runs";

// A run with no memory activity is folded whether loom inferred it or a program declared
// it; every empty field on the replay says who fills it; the list filters by agent;
// recalled keys open the memory and the replay links to Recall history for the run.

const listRuns = vi.fn<typeof import("../api").listRuns>();
const getRun = vi.fn();
const getRunReliance = vi.fn<(...args: unknown[]) => Promise<RunRelianceResponse>>();
const gradeRun = vi.fn<typeof import("../api").gradeRun>();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    // The page reads run.list a page at a time; these tests answer with the rows alone.
    listRunsPage: async (...args: Parameters<typeof actual.listRunsPage>) => {
      const runs = await listRuns(...args);
      return { runs, total: runs.length, paged: true };
    },
    getRun: (...args: unknown[]) => getRun(...args),
    getRunReliance: (...args: unknown[]) => getRunReliance(...args),
    gradeRun: (...args: Parameters<typeof actual.gradeRun>) => gradeRun(...args),
    // The Active tab's board, for a case that leaves History: it has no run to show.
    activeRuns: vi.fn(async () => ({
      runs: [],
      truncated: false,
      namespaces_read: [],
      repos_read: [],
      presence_scope: "maintainers",
      generated_at: "",
      ignored_args: [],
    })),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});

// A replay figure: the value under its label, and what its (i) says.
async function stat(dialog: HTMLElement, label: string): Promise<HTMLElement> {
  const term = await within(dialog).findByText(label, { selector: "dt" });
  return must(term.nextElementSibling as HTMLElement | null, `${label} value`);
}
async function helpOf(dialog: HTMLElement, label: string): Promise<string> {
  const about = within(dialog).getByRole("button", { name: `About ${label}` });
  act(() => about.focus());
  const text = (await screen.findByRole("tooltip")).textContent ?? "";
  act(() => about.blur());
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  return text;
}
// The toolbar's grade filter, picked by the value run.list takes.
async function pickGrade(value: string): Promise<void> {
  await userEvent.click(await screen.findByRole("button", { name: "Grade" }));
  await userEvent.click(
    must(document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`), `${value} item`),
  );
}

const row = (over: Partial<RunRow> = {}): RunRow => ({
  run_id: "r-hollow",
  agent: "reporter",
  user_id: "-",
  session_id: "-",
  goal: "ISSUE_TRIAGE issue_114194",
  user_request: "",
  expected_outcome: "",
  environment: "",
  model: "",
  consumer: "",
  status: "completed",
  started_at: "2026-09-21T17:00:00Z",
  completed_at: "2026-09-21T17:00:00Z",
  duration_ms: 17,
  final_response: "",
  confidence: 0,
  memories_used: [],
  memories_written: [],
  metadata: { work_type: "ISSUE_TRIAGE" },
  budget_usd: 0,
  budget_seconds: 0,
  grade: "",
  grade_source: "",
  grade_reason: "",
  graded_at: "",
  ...over,
});
const full = row({
  run_id: "r-full",
  agent: "claude-code",
  session_id: "s-1",
  memories_used: ["fact_a"],
  memories_written: ["note_b"],
  duration_ms: 90_000,
  goal: "fix the thing",
});

// One memory the run was served and its agent reported, as the run's read answers it.
const served = {
  kind: "memory",
  key: "fact_a",
  state: "reported",
  revisions: [{ versions: ["1796308329123456789"] }],
  last_served_at: "2026-09-21T17:00:01.000Z",
};

const detail = (over: Partial<RunGetResponse> = {}): RunGetResponse => ({
  found: true,
  run: null,
  recalled: 0,
  recalled_keys: [],
  observations: 0,
  turns: 0,
  cost_usd: 0,
  unpriced_turns: 0,
  elapsed_seconds: 0,
  over_budget: [],
  ...over,
});

describe("hasNoMemoryActivity", () => {
  it("folds an explicit hollow run and an implicit one alike; a run with any memory activity is not folded", () => {
    expect(hasNoMemoryActivity(row())).toBe(true);
    expect(hasNoMemoryActivity(row({ metadata: { implicit: true } }))).toBe(true);
    expect(hasNoMemoryActivity(row({ memories_used: ["k"] }))).toBe(false);
    expect(hasNoMemoryActivity(row({ memories_written: ["k"] }))).toBe(false);
  });

  // Fails when an open run, whose lists its close writes, is drawn as one that reported
  // nothing: the default list holds every open run.
  it("does not fold an open run", () => {
    expect(hasNoMemoryActivity(row({ status: "active", metadata: { implicit: true } }))).toBe(false);
  });
});

describe("Runs page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getRun.mockResolvedValue(detail());
    getRunReliance.mockResolvedValue({ found: true, items: [], truncated: false });
    // The open run is in the address: a run the test before left open would open here.
    window.history.replaceState(null, "", "/runs?runs_tab=history");
    useStore.setState({
      authed: true,
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      view: "runs",
      recallRunFilter: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, whoami: null, recallRunFilter: null });
  });

  it("asks run.list to fold runs with no memory activity, and refetches everything on the toggle", async () => {
    // The fold is the server's WHERE, so the page never sees the hollow rows until the
    // reader asks — the newest page of a chatty consumer can all be hollow, and slicing
    // after LIMIT would leave the page empty.
    listRuns.mockImplementation(async (_id, opts) => (opts?.memoryActivity === "with" ? [full] : [row(), full]));
    render(<Runs />);
    expect(await screen.findByText("fix the thing")).toBeInTheDocument();
    expect(screen.queryByText("ISSUE_TRIAGE issue_114194")).toBeNull();
    const [, first] = listRuns.mock.calls[0];
    expect(first?.memoryActivity).toBe("with");
    expect(first?.limit).toBe(50);
    fireEvent.click(screen.getByText("Show runs with no memory activity"));
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    const [, second] = listRuns.mock.calls[1];
    expect(second?.memoryActivity).toBe("");
    expect(await screen.findByText("ISSUE_TRIAGE issue_114194")).toBeInTheDocument();
    expect(screen.getByText("no memory activity")).toBeInTheDocument();
    // The label stays put; the checked state says the folded runs are shown.
    const toggle = screen.getByRole("checkbox", { name: "Show runs with no memory activity" });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByText("Hide runs with no memory activity")).toBeNull();
  });

  it("says so when the folded page is empty, without claiming there are no runs", async () => {
    listRuns.mockImplementation(async (_id, opts) => (opts?.memoryActivity === "with" ? [] : [row()]));
    render(<Runs />);
    expect(await screen.findByText("No runs with memory activity")).toBeInTheDocument();
    expect(screen.queryByText("No runs yet")).toBeNull();
    // The empty state's own action unfolds them.
    fireEvent.click(screen.getByRole("button", { name: "Show runs with no memory activity" }));
    expect(await screen.findByText("ISSUE_TRIAGE issue_114194")).toBeInTheDocument();
  });

  it("filters by agent through run.list", async () => {
    listRuns.mockResolvedValue([row(), full]);
    render(<Runs />);
    await screen.findByText("fix the thing");
    await userEvent.click(await screen.findByRole("button", { name: "Agent" }));
    // Click UI's Select items carry no option role; they are addressed by value.
    await userEvent.click(
      must(document.querySelector<HTMLElement>('[cui-select-item][data-value="reporter"]'), "reporter item"),
    );
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    const [, opts] = listRuns.mock.calls[1];
    expect(opts?.agent).toBe("reporter");
  });

  it("another namespace reads its runs for every agent, not the agent picked in the last", async () => {
    listRuns.mockResolvedValue([row(), full]);
    render(<Runs />);
    await screen.findByText("fix the thing");
    await userEvent.click(await screen.findByRole("button", { name: "Agent" }));
    await userEvent.click(
      must(document.querySelector<HTMLElement>('[cui-select-item][data-value="reporter"]'), "reporter item"),
    );
    await waitFor(() => expect(listRuns.mock.calls.at(-1)?.[1]?.agent).toBe("reporter"));
    const before = useStore.getState().identity!;
    act(() => useStore.setState({ identity: { ...before, namespace: `${before.namespace}-2` } }));
    await waitFor(() => expect(listRuns.mock.calls.at(-1)?.[0]).toMatchObject({ namespace: `${before.namespace}-2` }));
    expect(listRuns.mock.calls.at(-1)?.[1]?.agent).toBe("");
  });

  it("the replay of a hollow run says what each empty field would have needed", async () => {
    listRuns.mockResolvedValue([row()]);
    getRun.mockResolvedValue(detail({ run: row() }));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/reported no memory activity/)).toBeInTheDocument();
    expect(within(dialog).getByText(EMPTY_WHY.used)).toBeInTheDocument();
    expect(within(dialog).getByText(EMPTY_WHY.written)).toBeInTheDocument();
    // No top-level session: turns and cost cannot be joined, and the page says so.
    expect(within(dialog).getAllByText("no session")).toHaveLength(2);
    expect(await helpOf(dialog, "Turns")).toContain(EMPTY_WHY.noSession);
    expect(await helpOf(dialog, "Cost")).toContain(EMPTY_WHY.noSession);
    expect(within(dialog).queryByText(/inferred from a connection/)).toBeNull();
  });

  it("the replay of a hollow run the sweep closed does not say its agent completed it", async () => {
    const run = row({ metadata: { closed_by: "idle" }, duration_ms: 1 });
    listRuns.mockResolvedValue([run]);
    getRun.mockResolvedValue(detail({ run }));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      await within(dialog).findByText(/the agent started it and never completed it, naming nothing/),
    ).toBeInTheDocument();
    expect(within(dialog).getByText("Idle-closed")).toBeInTheDocument();
  });

  it("detail title reads Goal withheld", async () => {
    const off = row({
      run_id: "r-off",
      agent: "claude-code",
      session_id: "s-1",
      goal: "(off the record)",
      metadata: { off_record: true, off_record_spans: 1 },
    });
    listRuns.mockResolvedValue([off]);
    getRun.mockResolvedValue(detail({ run: off }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "Goal withheld: off the record" }));
    const dialog = await screen.findByRole("dialog", { name: "Goal withheld: off the record" });
    await waitFor(() => expect(getRun).toHaveBeenCalledTimes(1));
    expect(within(dialog).getByText("Off the record")).toBeInTheDocument();
    // An off-the-record run used and wrote nothing by design: it is not said to be hollow.
    expect(within(dialog).queryByText(/reported no memory activity/)).toBeNull();
  });

  it("breakdown shows no data for null", async () => {
    // A Codex session whose hooks saw no Loom tool and whose memories folder the scan
    // could not read whole: those counts are not known.
    const codex = row({
      ...full,
      agent: "codex",
      metadata: { store_writes: { client: "codex", loom: null, native: 2, harness: null, owner: "person:0" } },
    });
    listRuns.mockResolvedValue([codex]);
    // run.get reads the run's memories live: one written after the close counts too.
    getRun.mockResolvedValue(detail({ run: { ...codex, memories_written: ["note_b", "note_late"] } }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(getRun).toHaveBeenCalledTimes(1));
    expect(within(dialog).getByRole("heading", { name: "Where this run saved" })).toBeInTheDocument();
    expect(await stat(dialog, "Agent saves to Loom")).toHaveTextContent("no data");
    expect(await stat(dialog, "Agent saves to Codex memories")).toHaveTextContent("2");
    expect(await stat(dialog, "Written by the harness to Codex memories")).toHaveTextContent("no data");
    expect(await stat(dialog, "Hook captures")).toHaveTextContent("2");
  });

  it("a run with no store-write counts draws no breakdown", async () => {
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ run: full }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(getRun).toHaveBeenCalledTimes(1));
    expect(within(dialog).queryByText("Where this run saved")).toBeNull();
  });

  it("a replay that could not load says why", async () => {
    listRuns.mockResolvedValue([row()]);
    getRun.mockRejectedValue(new Error("the run store did not answer"));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      await within(dialog).findByText("Couldn't load the replay: the run store did not answer"),
    ).toBeInTheDocument();
  });

  // Fails when a failed read leaves the replay with no way to ask again, or the focus on
  // nothing once Retry leaves.
  it("a replay that could not load reads the run again on Retry", async () => {
    listRuns.mockResolvedValue([full]);
    getRun
      .mockRejectedValueOnce(new Error("the run store did not answer"))
      .mockResolvedValue(detail({ run: full, checks: [], summary: { done: "fixed the thing", dropped: [] } }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("Couldn't load the replay: the run store did not answer");
    fireEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    // The button leaves with the error: the focus goes to the section's heading.
    expect(within(dialog).getByRole("heading", { name: "Observations and cost" })).toHaveFocus();
    expect(await within(dialog).findByText("fixed the thing")).toBeInTheDocument();
    expect(getRun).toHaveBeenCalledTimes(2);
    expect(within(dialog).queryByText(/Couldn't load the replay/)).toBeNull();
  });

  // Fails when the replay drops the run's live state or its sections, or draws a section a
  // server a release behind did not send.
  it("the replay shows the run's state and sections when run.get carries them, and none when it does not", async () => {
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(
      detail({
        run: full,
        own: true,
        state: {
          state: "working",
          reason: "",
          state_since: "",
          repo: "acme/api",
          repo_id: "0123456789",
          branch: "feat/invoice",
          head_sha: "",
          base_commit: "",
          task_id: "",
          turn_open: true,
          waiting: "",
          waiting_since: "",
          live_signal_at: "2026-09-21T17:00:05Z",
          last_activity_at: "2026-09-21T17:01:00Z",
          doing: "",
          last_action: "",
          presence: "off",
          client: "claude-code",
          actor: "human:dev@example.com",
        },
        checks: [],
        decisions: [],
      }),
    );
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Working")).toBeInTheDocument();
    expect(within(dialog).getByText("feat/invoice")).toBeInTheDocument();
    // Sent and empty: named in one line, with no heading of its own.
    expect(within(dialog).getByText("No checks reported · No decisions recorded under this run")).toBeInTheDocument();
    expect(within(dialog).queryByRole("heading", { name: "Checks" })).toBeNull();
    // Not sent, not drawn.
    expect(within(dialog).queryByRole("heading", { name: "Summary" })).toBeNull();
    expect(within(dialog).queryByRole("heading", { name: "Questions" })).toBeNull();
    cleanup();
    window.history.replaceState(null, "", "/runs?runs_tab=history");

    getRun.mockResolvedValue(detail({ run: full }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const behind = await screen.findByRole("dialog");
    await within(behind).findByText("Observations");
    for (const name of ["Summary", "Checks", "Commits and PRs", "Intents", "Decisions", "Questions"]) {
      expect(within(behind).queryByRole("heading", { name })).toBeNull();
    }
  });

  it("a recalled key opens the memory and the replay links to Recall history for the run", async () => {
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ recalled: 2, recalled_keys: ["fact_a", "fact_c"], turns: 3, cost_usd: 0.0123 }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("fact_c")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "fact_c" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("fact_c");
    expect(within(dialog).getByText("$0.0123")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: /Recall history for this run/ }));
    expect(useStore.getState().view).toBe("recall");
    expect(useStore.getState().recallRunFilter).toBe("r-full");
  });

  it("copies the whole run id and session id, though the dialog shows them cut", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const runId = "run-0b7e4c2a-9f1d-4d8e-a3c5-6e2f1b9d7a40-claude-code";
    const sessionId = "session-5d1c9e7b-2a4f-4b6e-8c3d-9f0a1e2b3c4d";
    const long = { ...full, run_id: runId, session_id: sessionId };
    listRuns.mockResolvedValue([long]);
    getRun.mockResolvedValue(detail({ run: long }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    // The session id is shown cut to fit the header.
    expect(within(dialog).queryByText(`session ${sessionId}`)).toBeNull();
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Copy run id" }));
    });
    expect(writeText).toHaveBeenLastCalledWith(runId);
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Copy session id" }));
    });
    expect(writeText).toHaveBeenLastCalledWith(sessionId);
    expect(writeText).toHaveBeenCalledTimes(2);
  });

  it("offers no session id to copy on a run without a session", async () => {
    listRuns.mockResolvedValue([{ ...full, session_id: "-" }]);
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("button", { name: "Copy run id" })).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Copy session id" })).toBeNull();
  });

  it("shows the verdict run.get carries, which the list row does not", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    // run.list answers with RUNS_FIELDS alone, so the row has no grade fields.
    const listed = Object.fromEntries(RUNS_FIELDS.map((f) => [f, full[f as keyof RunRow]])) as unknown as RunRow;
    listRuns.mockResolvedValue([listed]);
    getRun.mockResolvedValue(detail({ run: { ...full, grade: "fail", grade_source: "ci", grade_reason: "red" } }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Graded as did not hold by ci: red")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Regrade: held up" })).toBeInTheDocument();
  });

  // Fails when a grade made in the open run's panel leaves the panel's status, or the row
  // behind it, as each was read before the grade.
  it("after a grade in the open run's panel, draws it in the panel's status and reads the list again", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    const passed = { ...full, grade: "pass", grade_source: "ci" };
    listRuns.mockResolvedValueOnce([passed]).mockResolvedValue([{ ...full, grade: "fail" }]);
    getRun.mockResolvedValue(detail({ run: passed }));
    gradeRun.mockResolvedValue({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    render(<Runs />);
    const listed = () =>
      within(must(screen.getByRole("button", { name: "fix the thing" }).closest<HTMLElement>("tr"), "the run's row"));
    await screen.findByText("fix the thing");
    expect(listed().getByText("Pass")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Regrade: did not hold" }));
    await waitFor(() =>
      expect(gradeRun).toHaveBeenCalledWith({ org: "dev", namespace: "ns" }, "r-full", "fail", "", "alice"),
    );
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    // The read the grade causes asks for the page on screen again.
    expect(listRuns.mock.calls[1][1]).toEqual(listRuns.mock.calls[0][1]);
    // A run graded fail is no green Completed.
    expect(await within(dialog).findByText("Ended")).toBeInTheDocument();
    expect(within(dialog).queryByText("Completed")).toBeNull();
    expect(within(dialog).getByText("Graded as did not hold by alice")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await listed().findByText("Fail")).toBeInTheDocument();
    expect(listed().queryByText("Pass")).toBeNull();
  });

  // Fails when a grade that answers after another run was opened is written into that
  // run's run.get answer, or when it reads no list.
  it("leaves the run open now as read when an earlier run's grade answers, and reads the list again", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    const other = { ...full, run_id: "r-other", goal: "the other run", grade: "pass", grade_source: "ci" };
    listRuns.mockResolvedValue([full, other]);
    getRun.mockImplementation(async (_scope: unknown, id: string) => detail({ run: id === "r-other" ? other : full }));
    let answer: (v: Awaited<ReturnType<typeof gradeRun>>) => void = () => {};
    gradeRun.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    let dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(gradeRun).toHaveBeenCalledTimes(1));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "the other run" }));
    dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Graded as held up by ci")).toBeInTheDocument();
    expect(listRuns).toHaveBeenCalledTimes(1);
    answer({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    expect(within(dialog).getByText("Graded as held up by ci")).toBeInTheDocument();
    expect(within(dialog).getByText("Completed")).toBeInTheDocument();
  });

  // Fails when the read a grade causes drops the grade filter picked: the list would draw
  // runs the filter leaves out.
  it("reads the list again under the grade filter picked", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ run: full }));
    gradeRun.mockResolvedValue({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    render(<Runs />);
    await screen.findByText("fix the thing");
    await pickGrade("ungraded");
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(3));
    expect(listRuns.mock.calls[2][1]?.grade).toBe("ungraded");
    expect(listRuns.mock.calls[2][1]).toEqual(listRuns.mock.calls[1][1]);
  });

  // Fails when closing the panel over a list the grade emptied leaves the focus on the
  // list's box, which then holds nothing and has no name to say.
  it("hands the focus to the page's heading when the grade took the list's only row", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    listRuns.mockResolvedValueOnce([full]).mockResolvedValueOnce([full]).mockResolvedValue([]);
    getRun.mockResolvedValue(detail({ run: full }));
    gradeRun.mockResolvedValue({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    // The page's heading is found under `main`, as the app lays it out.
    render(
      <main id="main">
        <Runs />
      </main>,
    );
    await screen.findByText("fix the thing");
    await pickGrade("ungraded");
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    // A press focuses the row's button, which the panel then remembers as its opener.
    await userEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    // The open dialog hides the page behind it from the accessibility tree.
    await waitFor(() => expect(screen.queryByRole("button", { name: "fix the thing", hidden: true })).toBeNull());
    expect(listRuns).toHaveBeenCalledTimes(3);
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(screen.getByRole("heading", { level: 1, name: "Runs" })).toHaveFocus());
  });

  // Fails when the panel is closed before the read the grade caused has answered, the row
  // then leaves the list with the focus on it, and the focus is left on the page.
  it("hands the focus on when the graded row leaves the list after the panel closed", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    let land: (rows: RunRow[]) => void = () => {};
    listRuns
      .mockResolvedValueOnce([full])
      .mockResolvedValueOnce([full])
      .mockImplementationOnce(() => new Promise((r) => (land = r)));
    getRun.mockResolvedValue(detail({ run: full }));
    gradeRun.mockResolvedValue({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    render(
      <main id="main">
        <Runs />
      </main>,
    );
    await screen.findByText("fix the thing");
    await pickGrade("ungraded");
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    await userEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(3));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // The row is still listed, and takes the focus back as the panel's opener.
    await waitFor(() => expect(screen.getByRole("button", { name: "fix the thing" })).toHaveFocus());
    await act(async () => land([]));
    await waitFor(() => expect(screen.queryByRole("button", { name: "fix the thing" })).toBeNull());
    expect(screen.getByRole("heading", { level: 1, name: "Runs" })).toHaveFocus();
  });

  // Fails when the read a grade caused moves the focus off a row that stays in the list.
  it("leaves the focus on the graded row when the read after the panel closed still lists it", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    let land: (rows: RunRow[]) => void = () => {};
    listRuns
      .mockResolvedValueOnce([full])
      .mockResolvedValueOnce([full])
      .mockImplementationOnce(() => new Promise((r) => (land = r)));
    getRun.mockResolvedValue(detail({ run: full }));
    gradeRun.mockResolvedValue({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    render(
      <main id="main">
        <Runs />
      </main>,
    );
    await screen.findByText("fix the thing");
    await pickGrade("ungraded");
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    await userEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(3));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(screen.getByRole("button", { name: "fix the thing" })).toHaveFocus());
    // The list is marked busy until the read lands.
    expect(screen.getByRole("table", { name: "Runs" })).toHaveAttribute("aria-busy", "true");
    await act(async () => land([full]));
    await waitFor(() => expect(screen.getByRole("table", { name: "Runs" })).not.toHaveAttribute("aria-busy"));
    expect(screen.getByRole("button", { name: "fix the thing" })).toHaveFocus();
  });

  // Fails when the read a grade caused fails after the panel closed, the error takes the
  // place of the row with the focus on it, and the focus is left on the page.
  it("hands the focus to the page's heading when the read a grade caused fails after the panel closed", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    let fail: (e: unknown) => void = () => {};
    listRuns
      .mockResolvedValueOnce([full])
      .mockResolvedValueOnce([full])
      .mockImplementationOnce(() => new Promise((_, reject) => (fail = reject)));
    getRun.mockResolvedValue(detail({ run: full }));
    gradeRun.mockResolvedValue({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    render(
      <main id="main">
        <Runs />
      </main>,
    );
    await screen.findByText("fix the thing");
    await pickGrade("ungraded");
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    await userEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(3));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(screen.getByRole("button", { name: "fix the thing" })).toHaveFocus());
    await act(async () => fail(new ApiError({ status: 503, message: "the run store did not answer" })));
    await waitFor(() => expect(screen.queryByRole("button", { name: "fix the thing" })).toBeNull());
    expect(screen.getByRole("heading", { level: 1, name: "Runs" })).toHaveFocus();
  });

  // Fails when History, drawn again after a grade, takes that grade for a new one: its
  // first read moves the focus from the page to the list, though no grade caused the read.
  it("moves no focus when History is opened again after a grade and reads its list", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    let land: (rows: RunRow[]) => void = () => {};
    listRuns
      .mockResolvedValueOnce([full])
      .mockResolvedValueOnce([full])
      .mockImplementationOnce(() => new Promise((r) => (land = r)));
    getRun.mockResolvedValue(detail({ run: full }));
    gradeRun.mockResolvedValue({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    render(
      <main id="main">
        <Runs />
      </main>,
    );
    await userEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // Another tab takes History off the page; coming back draws it again, and it reads.
    await userEvent.click(await screen.findByRole("tab", { name: "Active" }));
    await userEvent.click(screen.getByRole("tab", { name: "History" }));
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(3));
    // The focus is on the page's body when that read answers.
    act(() => (document.activeElement as HTMLElement).blur());
    expect(document.body).toHaveFocus();
    await act(async () => land([full]));
    await screen.findByRole("button", { name: "fix the thing" });
    expect(must(document.getElementById("runs-list"), "the list")).not.toHaveFocus();
    expect(screen.getByRole("heading", { level: 1, name: "Runs" })).not.toHaveFocus();
    expect(document.body).toHaveFocus();
  });

  // Fails when a run closed and opened again before its grade answered keeps the run.get
  // answer it asked for before the grade, which the grade is not in.
  it("reads the run again when its grade answers while the run, opened again, is still being read", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    listRuns.mockResolvedValue([full]);
    let early: (d: RunGetResponse) => void = () => {};
    getRun
      .mockResolvedValueOnce(detail({ run: full }))
      .mockImplementationOnce(() => new Promise((r) => (early = r)))
      .mockResolvedValue(detail({ run: { ...full, grade: "fail", grade_source: "alice" } }));
    let answer: (v: Awaited<ReturnType<typeof gradeRun>>) => void = () => {};
    gradeRun.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    let dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(gradeRun).toHaveBeenCalledTimes(1));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "fix the thing" }));
    dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(getRun).toHaveBeenCalledTimes(2));
    answer({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    await waitFor(() => expect(getRun).toHaveBeenCalledTimes(3));
    // The read asked before the grade answers last: it is not the one drawn.
    await act(async () => early(detail({ run: full })));
    expect(await within(dialog).findByText("Graded as did not hold by alice")).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Did not hold" })).toBeNull();
  });

  // Fails when a grade that answers in the same turn as the run's read, before the page has
  // drawn that read, takes the run for one still being read and reads it again.
  it("writes a grade into a read that answers in the same turn, and reads the run no more", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    listRuns.mockResolvedValue([full]);
    let late: (d: RunGetResponse) => void = () => {};
    getRun
      .mockResolvedValueOnce(detail({ run: full }))
      .mockImplementationOnce(() => new Promise((r) => (late = r)))
      .mockResolvedValue(detail({ run: { ...full, grade: "fail", grade_source: "alice" } }));
    let answer: (v: Awaited<ReturnType<typeof gradeRun>>) => void = () => {};
    gradeRun.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    let dialog = await screen.findByRole("dialog");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Did not hold" }));
    await waitFor(() => expect(gradeRun).toHaveBeenCalledTimes(1));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "fix the thing" }));
    dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(getRun).toHaveBeenCalledTimes(2));
    await act(async () => {
      late(detail({ run: full }));
      answer({ graded: 1, skipped_active: 0, unchanged: 0, proposals_decided: [] });
    });
    expect(await within(dialog).findByText("Graded as did not hold by alice")).toBeInTheDocument();
    expect(getRun).toHaveBeenCalledTimes(2);
  });

  // Fails when a run its client closed twice reads as closed once, with no word that its
  // response is the later close's while its status is the first's.
  it("says a run was closed more than once and which close its response and status come from", async () => {
    const twice = { ...full, final_response: "Second answer.", metadata: { closes: 2 } };
    listRuns.mockResolvedValue([twice]);
    getRun.mockResolvedValue(detail({ run: twice }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Closed 2 times")).toBeInTheDocument();
    expect(
      within(dialog).getByText("The newest response of the run's 2 closes; its status is the first close's."),
    ).toBeInTheDocument();
  });

  it("says nothing of closes for a run closed once", async () => {
    const once = { ...full, final_response: "The answer." };
    listRuns.mockResolvedValue([once]);
    getRun.mockResolvedValue(detail({ run: once }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("The answer.");
    expect(within(dialog).queryByText(/Closed \d+ times/)).toBeNull();
    expect(within(dialog).queryByText(/closes; its status/)).toBeNull();
  });

  it("shows the run's budget and which part of it the run went past", async () => {
    const budgeted = { ...full, budget_usd: 1, budget_seconds: 1800 };
    listRuns.mockResolvedValue([budgeted]);
    getRun.mockResolvedValue(detail({ run: budgeted, cost_usd: 1.25, elapsed_seconds: 42, over_budget: ["cost"] }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    const budget = await stat(dialog, "Budget");
    expect(budget).toHaveTextContent("$1.00 · 30m 0s · 42s elapsed · over cost");
  });

  it("shows a spend just past its budget to the place it went over", async () => {
    const budgeted = { ...full, budget_usd: 1 };
    listRuns.mockResolvedValue([budgeted]);
    getRun.mockResolvedValue(detail({ run: budgeted, cost_usd: 1.000004, over_budget: ["cost"] }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("$1.000004")).toBeInTheDocument();
    expect(await stat(dialog, "Budget")).toHaveTextContent("$1.00 · over cost");
  });

  it("spells a large spend with thousands separators, as the hint does", async () => {
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ cost_usd: 12345 }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("$12,345.00")).toBeInTheDocument();
  });

  it("a run with a time budget that has just begun shows 0s elapsed", async () => {
    const budgeted = { ...full, budget_seconds: 60 };
    listRuns.mockResolvedValue([budgeted]);
    getRun.mockResolvedValue(detail({ run: budgeted, elapsed_seconds: 0 }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await stat(dialog, "Budget")).toHaveTextContent("60s · 0s elapsed");
  });

  it("names the turns it could not price", async () => {
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ turns: 3, unpriced_turns: 2 }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await stat(dialog, "Turns")).toHaveTextContent("(2 unpriced)");
    expect(await helpOf(dialog, "Turns")).toContain(EMPTY_WHY.unpriced);
  });

  it("a run without a budget shows a dash", async () => {
    listRuns.mockResolvedValue([full]);
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await stat(dialog, "Budget")).toHaveTextContent("—");
  });

  it("drops a run.list answer that lands after the status filter changed", async () => {
    let answerAll: (v: RunRow[]) => void = () => {};
    listRuns
      .mockImplementationOnce(() => new Promise((r) => (answerAll = r)))
      .mockResolvedValueOnce([
        row({ run_id: "r-failed", status: "failed", goal: "the failed one", memories_used: ["k"] }),
      ]);
    render(<Runs />);
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(1));
    const statuses = screen.getByRole("group", { name: "Filter runs by status" });
    expect(within(statuses).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(within(statuses).getByRole("button", { name: "Failed" }));
    expect(within(statuses).getByRole("button", { name: "Failed" })).toHaveAttribute("aria-pressed", "true");
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    expect(listRuns.mock.calls[1][1]?.status).toBe("failed");
    expect(await screen.findByText("the failed one")).toBeInTheDocument();
    answerAll([full]);
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByText("fix the thing")).toBeNull();
    expect(screen.getByText("the failed one")).toBeInTheDocument();
  });

  it("the drawer for run Y never shows run X's replay when X's run.get lands last", async () => {
    const other = row({ run_id: "r-other", goal: "the other run", memories_used: ["k"] });
    listRuns.mockResolvedValue([full, other]);
    let answerX: (v: RunGetResponse) => void = () => {};
    getRun
      .mockImplementationOnce(() => new Promise((r) => (answerX = r)))
      .mockResolvedValueOnce(detail({ recalled: 1, recalled_keys: ["key_from_y"] }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    let dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "the other run" }));
    dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("key_from_y")).toBeInTheDocument();
    answerX(detail({ recalled: 1, recalled_keys: ["key_from_x"] }));
    await new Promise((r) => setTimeout(r, 0));
    expect(within(dialog).queryByText("key_from_x")).toBeNull();
    expect(within(dialog).getByText("key_from_y")).toBeInTheDocument();
  });

  it("shows what the run read after the memories the agent used", async () => {
    listRuns.mockResolvedValue([full]);
    getRunReliance.mockResolvedValue({ found: true, items: [served], truncated: false });
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByRole("table", { name: "What this run read" })).toBeInTheDocument();
    expect(getRunReliance).toHaveBeenCalledWith({ org: "dev", namespace: "ns" }, "r-full", []);
    const headings = within(dialog)
      .getAllByRole("heading", { level: 3 })
      .map((h) => h.textContent);
    expect(headings.indexOf("Memories the agent used")).toBeGreaterThanOrEqual(0);
    expect(headings.indexOf("What this run read")).toBeGreaterThan(headings.indexOf("Memories the agent used"));
    // The reported key is still a chip of its own section, beside the item's row above.
    expect(within(dialog).getAllByRole("button", { name: "fact_a" })).toHaveLength(2);
  });

  it("a run opened in an MCP session says its list holds that session's reads", async () => {
    listRuns.mockResolvedValue([row({ ...full, metadata: { session_run: `mcp-${"5e".repeat(20)}` } })]);
    getRunReliance.mockResolvedValue({ found: true, items: [served], truncated: false });
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("table", { name: "What this run read" });
    expect(dialog).toHaveTextContent("The list also holds the reads that session made while the run was open");
  });

  it("a run that names no session's run is not said to list a session's reads", async () => {
    listRuns.mockResolvedValue([full]);
    getRunReliance.mockResolvedValue({ found: true, items: [served], truncated: false });
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("table", { name: "What this run read" });
    expect(dialog).not.toHaveTextContent("reads that session made");
  });

  it("an inferred run with reads on record is not said to have recalled nothing", async () => {
    const run = row({ metadata: { implicit: true } });
    listRuns.mockResolvedValue([run]);
    getRun.mockResolvedValue(detail({ run }));
    getRunReliance.mockResolvedValue({ found: true, items: [served], truncated: false });
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByRole("table", { name: "What this run read" })).toBeInTheDocument();
    const alert = await within(dialog).findByText(/inferred from a connection/);
    expect(alert).toHaveTextContent("the agent named nothing it used and wrote nothing under it");
    expect(dialog).not.toHaveTextContent(/recalled and wrote nothing|did no memory work/);
  });

  // Fails when the replay counts what the run recalled from the recall history beside a list
  // of the reads on record that says otherwise, as "n/a" or 0 beside a list of items.
  it("counts what the run read from the reads on record alone", async () => {
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ run: full, recalled: -1 }));
    getRunReliance.mockResolvedValue({
      found: true,
      items: [
        served,
        { ...served, key: "fact_b", state: "returned" },
        { ...served, key: "fact_c", state: "reported_and_served" },
      ],
      truncated: false,
    });
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("3 served to this run · 2 reported as used")).toBeInTheDocument();
    expect(within(dialog).queryByText("Recalled", { selector: "dt" })).toBeNull();
    expect(dialog).not.toHaveTextContent("n/a");
  });

  it("a server that does not serve the read draws no section and keeps the reported chips", async () => {
    listRuns.mockResolvedValue([full]);
    getRunReliance.mockRejectedValue(new ApiError({ status: 404 }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(getRunReliance).toHaveBeenCalledTimes(1));
    await within(dialog).findByText("Observations", { selector: "dt" });
    expect(within(dialog).queryByRole("heading", { name: "What this run read" })).toBeNull();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "fact_a" })).toBeInTheDocument();
  });

  it("with the trace log off and no recalled keys, draws no recall history to link to", async () => {
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ recalled: -1 }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("Observations", { selector: "dt" });
    expect(within(dialog).queryByRole("heading", { name: "Recall history" })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: /Recall history for this run/ })).toBeNull();
  });

  // Fails when a closed run's replay draws its status twice, or an open run's says "Active"
  // under the live state that says what it is doing.
  it("draws the run's status once", async () => {
    const live = (s: "working" | "completed") => ({
      state: s,
      reason: "",
      state_since: "2026-09-21T17:05:00Z",
      repo: "acme/api",
      repo_id: "0123456789",
      branch: "feat/invoice",
      head_sha: "",
      base_commit: "",
      task_id: "",
      turn_open: false,
      waiting: "",
      waiting_since: "",
      live_signal_at: "2026-09-21T17:00:05Z",
      last_activity_at: "2026-09-21T17:01:00Z",
      doing: "",
      last_action: "",
      presence: "off" as const,
      client: "claude-code",
      actor: "human:dev@example.com",
    });
    listRuns.mockResolvedValue([full]);
    getRun.mockResolvedValue(detail({ run: full, state: live("completed") }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    let dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("feat/invoice");
    expect(within(dialog).getAllByText("Ended")).toHaveLength(1);
    cleanup();
    window.history.replaceState(null, "", "/runs?runs_tab=history");

    const active = { ...full, status: "active" as const, duration_ms: 0 };
    listRuns.mockResolvedValue([active]);
    getRun.mockResolvedValue(detail({ run: active, state: live("working") }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Working")).toBeInTheDocument();
    expect(within(dialog).queryByText("Active")).toBeNull();
    cleanup();
    window.history.replaceState(null, "", "/runs?runs_tab=history");

    // Listed while active, opened after its close: run.get's status is drawn.
    listRuns.mockResolvedValue([active]);
    getRun.mockResolvedValue(detail({ run: full, state: live("completed") }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Ended")).toBeInTheDocument();
  });

  // Fails when an open run is said to have reported no memory activity: its close reports.
  it("says nothing of memory activity on an open run", async () => {
    const open = row({ status: "active", duration_ms: 0 });
    listRuns.mockResolvedValue([open]);
    getRun.mockResolvedValue(detail({ run: open }));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("Observations");
    expect(within(dialog).queryByText(/reported no memory activity|inferred from a connection/)).toBeNull();
  });

  // Fails when a close the client sent is said to be Loom's: a `closed_by` Loom never writes.
  it("says an inferred run its client closed was closed by its client", async () => {
    const run = row({ metadata: { implicit: true, closed_by: "sdk_close" } });
    listRuns.mockResolvedValue([run]);
    getRun.mockResolvedValue(detail({ run }));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    const alert = await within(dialog).findByText(/inferred from a connection/);
    expect(alert).toHaveTextContent("its client closed it rather than the agent completing it");
    // The client's close reported the status, so the banner does not deny it.
    expect(alert).not.toHaveTextContent(/Loom closed it|not a reported outcome/);
  });

  // Fails when a run Loom closed at its MCP session's end is said to have closed on idle.
  it("says a hollow inferred run closed when its session ended", async () => {
    const run = row({ metadata: { implicit: true, closed_by: "mcp_session_end" } });
    listRuns.mockResolvedValue([run]);
    getRun.mockResolvedValue(detail({ run }));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    const alert = await within(dialog).findByText(/inferred from a connection/);
    expect(alert).toHaveTextContent("Loom closed it when its session ended");
    expect(alert).not.toHaveTextContent(/idle/);
    expect(within(dialog).getByText("Session ended")).toBeInTheDocument();
  });

  // Fails when the replay says a run wrote nothing while run.get's live read lists a write:
  // the list row holds what the run's close counted.
  it("judges whether a run wrote anything by run.get's live read", async () => {
    listRuns.mockResolvedValue([row()]);
    getRun.mockResolvedValue(detail({ run: row({ memories_written: ["note_late"] }) }));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByRole("button", { name: "note_late" })).toBeInTheDocument();
    expect(within(dialog).queryByText(/reported no memory activity/)).toBeNull();
  });

  // Fails when a run that reported only a misleading memory is said to have reported none
  // until run.get answers: its list row does not name that memory.
  it("says nothing of memory activity before run.get answers", async () => {
    listRuns.mockResolvedValue([row()]);
    let answer: (v: RunGetResponse) => void = () => {};
    getRun.mockImplementation(() => new Promise((r) => (answer = r)));
    render(<Runs />);
    fireEvent.click(await screen.findByText("Show runs with no memory activity"));
    fireEvent.click(await screen.findByRole("button", { name: "ISSUE_TRIAGE issue_114194" }));
    const dialog = await screen.findByRole("dialog");
    const none = () => within(dialog).queryByText(/reported no memory activity/);
    expect(none()).toBeNull();
    answer(detail({ run: row({ misled: ["old_port"] }) }));
    expect(await within(dialog).findByRole("button", { name: "old_port" })).toBeInTheDocument();
    expect(none()).toBeNull();
  });

  // Fails when what the run did on the way comes before what it was asked, how it ended,
  // its grade, its memories and its cost.
  it("tells the run's story before what it did on the way", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] } });
    const told = { ...full, user_request: "fix the invoice total", final_response: "Fixed it." };
    listRuns.mockResolvedValue([told]);
    getRun.mockResolvedValue(detail({ run: told, summary: { done: "fixed the thing", dropped: [] }, checks: [] }));
    render(<Runs />);
    fireEvent.click(await screen.findByRole("button", { name: "fix the thing" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("fixed the thing");
    const headings = within(dialog)
      .getAllByRole("heading")
      .map((h) => h.textContent);
    const story = [
      "User request",
      "Final response",
      "Did it hold up?",
      "Memories the agent used",
      "Memories this run wrote",
      "Observations and cost",
      "Summary",
    ];
    expect(headings.filter((h) => story.includes(h ?? ""))).toEqual(story);
  });

  it("filters by grade through run.list", async () => {
    listRuns.mockResolvedValue([row(), full]);
    render(<Runs />);
    await screen.findByText("fix the thing");
    await pickGrade("fail");
    await waitFor(() => expect(listRuns).toHaveBeenCalledTimes(2));
    expect(listRuns.mock.calls[1][1]?.grade).toBe("fail");
  });
});
