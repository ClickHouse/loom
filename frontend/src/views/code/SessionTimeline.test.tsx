import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, isAuthDisabled, type CodeRepoSummary } from "../../api";
import { codeAgentSessions, codeSessionTimeline, type CodeSessionTimeline } from "../../api/agentUse";
import { recordMemoryOutcome } from "../../api/memoryLifecycle";
import { sessionReceipt, type MemoryRead, type SessionReceipt } from "../../api/session";
import { MemoryInspector } from "../../components/MemoryInspector";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { sessionRow, sessionsPage, timeline, timelineStep } from "../../test/agentUse";
import { codeRepoFixture } from "../../test/codeRepos";
import { must } from "../../test/must";
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { memoryRead, noReceipt, receiptOf, servedMemory, sessionCost } from "../../test/session";
import { SessionTimelinePage } from "./SessionTimeline";

// One session in order: code calls and the local reads and searches its code hook checked,
// and the answers that served it memories, each row expanding in place; what it cost; the
// calls that named no session in a lane of their own; and what only one of two compared
// sessions touched.

vi.mock("../../api/agentUse", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/agentUse")>()),
  codeSessionTimeline: vi.fn(),
  codeAgentSessions: vi.fn(),
}));
vi.mock("../../api/session", () => ({ sessionReceipt: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getMemory: vi.fn(),
  isAuthDisabled: vi.fn(),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../../api/memoryLifecycle", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/memoryLifecycle")>()),
  recordMemoryOutcome: vi.fn(),
}));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

const SESSION = "sess-0001-aaaa-bbbb";
const MAIN: CodeRepoSummary = { ...codeRepoFixture, namespace: "code-app", repo: "acme/app", branch: "main" };
const DEV: CodeRepoSummary = { ...MAIN, namespace: "code-app-dev", branch: "dev" };
const START = "2026-12-10T10:00:00Z";
const at = (s: number) => new Date(Date.parse(START) + s * 1000).toISOString();

const search = timelineStep({
  kind: "code_call",
  ts: START,
  op: "code.search",
  query: "where is the cart total computed",
  route: "hybrid",
  returned_paths: ["src/cart.py", "src/total.py"],
  returned_ids: ["sym:cart.total"],
  result_count: 2,
  origin: "tool",
  trace_run_id: "trace-0001",
  tool: "",
  path: "",
  decision: "",
  reason: "",
  outcome: "followed",
});
const answer = timelineStep({
  ts: at(42),
  tool: "Read",
  path: "src/cart.py",
  start_line: 10,
  end_line: 40,
  decision: "answered",
  reason: "",
  event_id: "ev-answer",
  op: "code.read",
  outcome: "re_ran",
});
const rerun = timelineStep({
  ts: at(12 * 60 + 4),
  tool: "Bash:cat",
  path: "src/cart.py",
  decision: "ran_locally",
  reason: "repeat_allowed",
  follow: "re_ran",
  event_id: "ev-rerun",
  follows: "ev-answer",
});
const workaround = timelineStep({
  ts: at(13 * 60),
  tool: "Grep",
  path: "src/cart.py",
  decision: "ran_locally",
  reason: "single_file_grep",
  follow: "worked_around",
  event_id: "ev-around",
  follows: "ev-elsewhere",
});
const STEPS = [search, answer, rerun, workaround];
const lane = timelineStep({
  kind: "code_call",
  ts: at(300),
  op: "code.callers",
  query: "callers of total",
  result_count: 3,
  trace_run_id: "trace-lane",
  tool: "",
  path: "",
  decision: "",
  reason: "",
});

/** A read that lands when the test says. */
function pending<T>(): { promise: Promise<T>; land: (value: T) => Promise<void> } {
  let resolve: (value: T) => void = () => {};
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, land: (value) => act(async () => resolve(value)) };
}

/** What a server a release behind answers for an op it does not serve. */
const absent = () => new ApiError({ status: 404, code: "UNKNOWN_OP" });
const navigate = vi.fn();
const askedTimeline = () => vi.mocked(codeSessionTimeline).mock.calls.map(([q]) => q);
const askedSessions = () => vi.mocked(codeAgentSessions).mock.calls.map(([q]) => q);

function show(address = `/repositories?session=${SESSION}`, state: unknown = null) {
  window.history.replaceState(state, "", address);
  return render(<SessionTimelinePage org="dev" session={SESSION} repos={[MAIN, DEV]} />);
}

const steps = () => must(document.getElementById("session-steps"), "the steps");
const rows = (list: HTMLElement) => [...list.querySelectorAll<HTMLElement>(".list-row")];
const head = (row: HTMLElement) => must(row.querySelector<HTMLElement>("[data-row-open]"), "the row's head");

async function tipOf(el: HTMLElement): Promise<string> {
  act(() => el.focus());
  return (await screen.findByRole("tooltip")).textContent ?? "";
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-10T12:00:00Z") });
  navigate.mockReset();
  useStore.setState({ navigate });
  vi.mocked(codeSessionTimeline).mockReset().mockResolvedValue(timeline(STEPS));
  vi.mocked(sessionReceipt).mockReset().mockRejectedValue(absent());
  vi.mocked(codeAgentSessions).mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("a session's timeline", () => {
  it("reads the session over the last 30 days and draws its steps in order, each after the start", async () => {
    const { container } = show();
    await screen.findByText("4 steps", { exact: false });
    expect(askedTimeline()).toEqual([{ org: "dev", session_id: SESSION, compare_with: "", since_hours: 720 }]);
    const [call, read, cat, grep] = rows(steps());
    expect([call, read, cat, grep].map((r) => head(r).querySelector("time [aria-hidden]")?.textContent)).toEqual([
      "+0:00",
      "+0:42",
      "+12:04",
      "+13:00",
    ]);
    expect(head(call)).toHaveTextContent("Code search");
    expect(head(call)).toHaveTextContent("where is the cart total computed");
    expect(call).toHaveTextContent("2 results");
    expect(head(read)).toHaveTextContent("Read");
    expect(head(read)).toHaveTextContent("src/cart.py:10-40");
    expect(read).toHaveTextContent("answered from the index");
    expect(head(cat)).toHaveTextContent("Shell read (cat)");
    expect(within(cat).getByText("ran locally: asked again after an answer")).toBeInTheDocument();
    // No op name outside a row's details.
    expect(steps()).not.toHaveTextContent("code.search");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says each step's time after the start to a screen reader", async () => {
    show();
    await screen.findByText("4 steps", { exact: false });
    const cat = rows(steps())[2];
    expect(must(head(cat).querySelector("time .sr-only"), "time").textContent).toBe(
      "12 min 4 s after the session started",
    );
  });

  it("opens a row with Enter: the op in mono, what it returned once each and its trace id to copy", async () => {
    const user = userEvent.setup();
    // A call lists a file once per unit it returned from it.
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline([{ ...search, returned_paths: ["src/cart.py", "src/cart.py", "src/total.py"] }, ...STEPS.slice(1)]),
    );
    show();
    await screen.findByText("4 steps", { exact: false });
    const call = rows(steps())[0];
    act(() => head(call).focus());
    await user.keyboard("{Enter}");
    expect(head(call)).toHaveAttribute("aria-expanded", "true");
    const op = within(call).getByText("code.search");
    expect(op.closest("dd")).toHaveClass("font-mono");
    expect(within(call).getAllByText("src/cart.py")).toHaveLength(1);
    expect(within(call).getByText("src/total.py")).toBeInTheDocument();
    expect(within(call).getByText("sym:cart.total")).toBeInTheDocument();
    expect(within(call).getByText("trace-0001")).toBeInTheDocument();
    expect(within(call).getByRole("button", { name: "Copy trace id" })).toBeInTheDocument();
  });

  it("hides a query its reader may not read, and a restricted repository's path", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline([
        { ...search, query: "", query_hidden: true },
        { ...answer, path: "a3f9c2d1e0", redacted: true },
      ]),
    );
    show();
    expect(await screen.findByText("query hidden: visible to its author and maintainers")).toBeInTheDocument();
    expect(screen.getByText("path hidden: restricted repository")).toBeInTheDocument();
    expect(screen.queryByText(/a3f9c2d1e0/)).toBeNull();
  });

  it("gives a local step's path in full in its details, never a restricted repository's", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline([answer, { ...answer, path: "a3f9c2d1e0", redacted: true }]),
    );
    show();
    await screen.findByText("2 steps", { exact: false });
    const [read, restricted] = rows(steps());
    await user.click(head(read));
    expect(within(read).getByText("Path").nextElementSibling).toHaveTextContent("src/cart.py:10-40");
    await user.click(head(restricted));
    expect(within(restricted).getByText("Decision")).toBeInTheDocument();
    expect(within(restricted).queryByText("Path")).toBeNull();
    expect(restricted).not.toHaveTextContent("a3f9c2d1e0");
  });

  it("shows no query of a restricted repository's code call, in the row or its details", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([{ ...search, query: "9f2c41ab", redacted: true }]));
    show();
    const call = must(
      (await screen.findByText("query hidden: restricted repository")).closest<HTMLElement>(".list-row"),
      "the row",
    );
    act(() => head(call).focus());
    await user.keyboard("{Enter}");
    expect(head(call)).toHaveAttribute("aria-expanded", "true");
    expect(within(call).getByText("code.search")).toBeInTheDocument();
    expect(call).not.toHaveTextContent("9f2c41ab");
  });

  it("draws re-ran and worked around as warnings, and an answer's outcome", async () => {
    show();
    await screen.findByText("4 steps", { exact: false });
    const [call, read, cat, grep] = rows(steps());
    expect(within(call).getByText("outcome: followed")).toBeInTheDocument();
    expect(within(read).getByText("outcome: re-ran")).toBeInTheDocument();
    const badge = (row: HTMLElement, text: string) =>
      must(within(row).getByText(text).closest<HTMLElement>("[role=note]"), text);
    expect(badge(cat, "re-ran").querySelector('[class*="state_warning"]')).not.toBeNull();
    expect(badge(grep, "worked around").querySelector('[class*="state_warning"]')).not.toBeNull();
    expect(badge(call, "outcome: followed").querySelector('[class*="state_success"]')).not.toBeNull();
    expect(await tipOf(badge(cat, "re-ran"))).toBe(
      "The agent repeated the refused call, and the hook let it run. Code: re_ran.",
    );
  });

  it("goes from a follow-up to its answer when it is loaded, and says so when it is not", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("4 steps", { exact: false });
    const [, read, cat, grep] = rows(steps());
    await user.click(head(grep));
    expect(within(grep).getByText("an answer not on this page")).toBeInTheDocument();
    await user.click(head(cat));
    await user.click(within(cat).getByRole("button", { name: "the answer at +0:42" }));
    expect(head(read)).toHaveAttribute("aria-expanded", "true");
    expect(head(read)).toHaveFocus();
  });

  it("keeps the calls that named no session in a lane of their own, folded, never counted", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { unattributed: [lane], own: true }));
    show();
    await screen.findByText("4 steps", { exact: false });
    expect(screen.getByText("4 steps", { exact: false })).not.toHaveTextContent("5");
    expect(rows(steps())).toHaveLength(4);
    expect(steps()).not.toHaveTextContent("callers of total");
    const fold = screen.getByRole("button", { name: "Session unknown" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(await tipOf(screen.getByRole("button", { name: "About Session unknown" }))).toMatch(
      /^Your account made these code tool calls in this session's time window;/,
    );
    await user.click(fold);
    const laneList = must(document.getElementById("session-unknown"), "the lane");
    expect(rows(laneList)).toHaveLength(1);
    expect(laneList).toHaveTextContent("callers of total");
  });

  it("names the person whose calls the lane holds when the session is someone else's", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { unattributed: [lane] }));
    show();
    await screen.findByText("4 steps", { exact: false });
    expect(
      screen.getByText("You see this session as a maintainer of the repositories it touched."),
    ).toBeInTheDocument();
    expect(await tipOf(screen.getByRole("button", { name: "About Session unknown" }))).toMatch(
      /^dana@acme\.dev made these code tool calls/,
    );
  });

  it("names the repository on each row when a lane call is on another repository than the steps", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline(STEPS, { unattributed: [{ ...lane, namespace: "code-app-dev" }], own: true }),
    );
    show();
    await screen.findByText("4 steps", { exact: false });
    await user.click(screen.getByRole("button", { name: "Session unknown" }));
    const laneList = must(document.getElementById("session-unknown"), "the lane");
    expect(within(rows(laneList)[0]).getByText("acme/app @ dev")).toBeInTheDocument();
    expect(within(rows(steps())[0]).getByText("acme/app @ main")).toBeInTheDocument();
  });

  it("marks what only this session touched, lists both sides, and drops the compare in place", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline(
        STEPS.map((s, i) => ({ ...s, only_here: i === 0 })),
        {
          compare: {
            session_id: "sess-other-0002",
            only_here: { paths: ["src/total.py"], symbols: ["sym:cart.total"] },
            only_there: { paths: Array.from({ length: 12 }, (_, i) => `src/other${i}.py`), symbols: [] },
          },
        },
      ),
    );
    show(`/repositories?session=${SESSION}&compare=sess-other-0002&hours=48`);
    await screen.findByText("4 steps", { exact: false });
    expect(askedTimeline()[0]).toMatchObject({ compare_with: "sess-other-0002", since_hours: 48 });
    const [call, read] = rows(steps());
    expect(within(call).getByText("only in this session")).toBeInTheDocument();
    expect(within(read).queryByText("only in this session")).toBeNull();
    const here = must(
      screen.getByRole("heading", { name: "Only in this session" }).parentElement?.parentElement,
      "side",
    );
    expect(here).toHaveTextContent("Files (1)src/total.py");
    expect(here).toHaveTextContent("Symbols (1)sym:cart.total");
    const there = must(
      screen.getByRole("heading", { name: "Only in sess-other-0" }).parentElement?.parentElement,
      "side",
    );
    expect(there).toHaveTextContent("Files (12)");
    expect(within(there).queryByText("src/other11.py")).toBeNull();
    await user.click(within(there).getByRole("button", { name: "Show all 12" }));
    expect(within(there).getByText("src/other11.py")).toBeInTheDocument();

    const length = window.history.length;
    await user.click(screen.getByRole("button", { name: "Stop comparing" }));
    expect(window.location.search).toBe(`?session=${SESSION}&hours=48`);
    expect(window.history.length).toBe(length);
    await waitFor(() => expect(askedTimeline().at(-1)).toMatchObject({ compare_with: "" }));
  });

  it("opens the compared session with the way back to this one", async () => {
    const user = userEvent.setup();
    show(`/repositories?session=${SESSION}&compare=sess-other-0002`);
    await screen.findByText("4 steps", { exact: false });
    await user.click(screen.getByRole("button", { name: "Open sess-other-0" }));
    expect(navigate).toHaveBeenCalledWith("code", {
      query: { session: "sess-other-0002", hours: "720" },
      back: "session sess-0001-aa",
    });
  });

  it("draws a compare only from the read made with it, and names the window it read", async () => {
    const user = userEvent.setup();
    const next = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(
        timeline(
          STEPS.map((s, i) => ({ ...s, only_here: i === 0 })),
          {
            compare: {
              session_id: "sess-other-0002",
              only_here: { paths: ["src/total.py"], symbols: [] },
              only_there: { paths: ["src/other.py"], symbols: [] },
            },
          },
        ),
      )
      .mockReturnValueOnce(next.promise);
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([]));
    show(`/repositories?session=${SESSION}&compare=sess-other-0002&hours=48`);
    expect(await screen.findByRole("heading", { name: "Only in sess-other-0" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Compare with…" }));
    const dialog = screen.getByRole("dialog", { name: "Compare with another session" });
    await user.type(within(dialog).getByRole("textbox", { name: "Session id" }), "sess-pasted-1");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    // Until the pasted session's read lands, the steps on screen are another compare's.
    expect(screen.getByText("Compared with sess-pasted-")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /^Only in / })).toBeNull();
    expect(screen.queryByText(/nothing is compared/)).toBeNull();
    expect(screen.queryByText("only in this session")).toBeNull();
    await next.land(timeline(STEPS));
    expect(
      await screen.findByText(
        "No step of sess-pasted- is recorded in the repositories you can read in the last 2 days, so nothing is compared.",
      ),
    ).toBeInTheDocument();
  });

  it("reads a failed compare again at Try again, and draws the compare from that read", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS))
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockResolvedValueOnce(
        timeline(STEPS, {
          compare: {
            session_id: "sess-pasted-1",
            only_here: { paths: ["src/total.py"], symbols: [] },
            only_there: { paths: ["src/other.py"], symbols: [] },
          },
        }),
      );
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([]));
    show(`/repositories?session=${SESSION}&hours=48`);
    await screen.findByText("4 steps", { exact: false });
    await user.click(screen.getByRole("button", { name: "Compare with…" }));
    const dialog = screen.getByRole("dialog", { name: "Compare with another session" });
    await user.type(within(dialog).getByRole("textbox", { name: "Session id" }), "sess-pasted-1");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    expect(await screen.findByText(/^Showing the last read; couldn't refresh the session: /)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /^Only in / })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(askedTimeline()).toHaveLength(3);
    expect(askedTimeline()[2]).toEqual(askedTimeline()[1]);
    expect(askedTimeline()[2]).toMatchObject({ compare_with: "sess-pasted-1", since_hours: 48 });
    expect(await screen.findByRole("heading", { name: "Only in sess-pasted-" })).toBeInTheDocument();
    expect(screen.queryByText(/couldn't refresh the session/)).toBeNull();
  });

  it("offers Load more only on the read the address names, and loads the new read's next page", async () => {
    const user = userEvent.setup();
    const next = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c-compared" }))
      .mockReturnValueOnce(next.promise)
      .mockResolvedValueOnce(timeline(STEPS.slice(2), { total_steps: 4 }));
    show(`/repositories?session=${SESSION}&compare=sess-other-0002`);
    expect(await screen.findByText("2 of 4 steps")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Stop comparing" }));
    // The cursor on screen is bound to the compare the page has left.
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    await next.land(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c-alone" }));
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(rows(steps())).toHaveLength(4));
    expect(askedTimeline()).toHaveLength(3);
    expect(askedTimeline()[2]).toMatchObject({ compare_with: "", cursor: "c-alone" });
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("offers to look back 180 days when nothing is recorded for the session", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([]));
    const { container } = show();
    expect(await screen.findByText("No code lookups to show")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Nothing is recorded for this session in the repositories you can read in the last 30 days. You see your own sessions; a repository's maintainers see everyone's.",
      ),
    ).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Look back 180 days" }));
    await waitFor(() => expect(askedTimeline().at(-1)).toMatchObject({ since_hours: 4320 }));
    expect(window.location.search).toBe(`?session=${SESSION}&hours=4320`);
    expect(await screen.findByText(/in the last 180 days\./)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Look back 180 days" })).toBeNull();
  });

  it("says when the deployment records no code lookups", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([], { empty_reason: "trace_log_off" }));
    show();
    expect(await screen.findByText("Code lookups are not recorded here")).toBeInTheDocument();
  });

  it("says a session cut at 5,000 steps is, and loads the next page by its cursor", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2", truncated: true }))
      .mockResolvedValueOnce(timeline(STEPS.slice(2), { total_steps: 4 }));
    show();
    expect(await screen.findByText("More than 5,000 steps.")).toBeInTheDocument();
    expect(screen.getByText("2 of 4 steps")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(rows(steps())).toHaveLength(4));
    expect(askedTimeline()[1]).toMatchObject({ cursor: "c2", session_id: SESSION });
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("goes back to the place it was opened from, else to Repositories", async () => {
    const user = userEvent.setup();
    const back = vi.spyOn(window.history, "back").mockImplementation(() => {});
    show(`/repositories?session=${SESSION}`, { loomBack: "Agent use of acme/app" });
    await user.click(await screen.findByRole("button", { name: "Back to Agent use of acme/app" }));
    expect(back).toHaveBeenCalled();
    cleanup();

    show();
    await user.click(await screen.findByRole("button", { name: "Back to Repositories" }));
    expect(navigate).toHaveBeenCalledWith("code", { query: {} });
  });

  it("says a server that does not show timelines does not", async () => {
    vi.mocked(codeSessionTimeline).mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    show();
    expect(await screen.findByText("This server does not show session timelines yet.")).toBeInTheDocument();
  });
});

describe("Compare with…", () => {
  const own = sessionRow({ session_id: "sess-own-0009", own: true, actor: "me@acme.dev", checked: 3 });
  const other = sessionRow({
    session_id: "sess-lee-0010",
    actor: "lee@acme.dev",
    namespaces: ["code-app-dev", "code-app"],
    first_ts: "2026-11-01T12:00:00Z",
  });

  async function openDialog(user: ReturnType<typeof userEvent.setup>) {
    show();
    await user.click(await screen.findByRole("button", { name: "Compare with…" }));
    return screen.getByRole("dialog", { name: "Compare with another session" });
  }

  it("lists this repository's sessions, or every one the caller reads, never this one or one without code", async () => {
    const user = userEvent.setup();
    const recalled = sessionRow({ session_id: "sess-recalled-4", namespaces: [], memories_served: 2 });
    vi.mocked(codeAgentSessions).mockResolvedValue(
      sessionsPage([own, other, sessionRow({ session_id: SESSION }), recalled], { next_cursor: "c2" }),
    );
    const dialog = await openDialog(user);
    await within(dialog).findByRole("button", { name: /^you · Claude Code · main · / });
    expect(askedSessions()[0]).toEqual({ org: "dev", namespace: "code-app", since_days: 28 });
    expect(
      within(dialog).getByRole("button", { name: /^lee@acme\.dev · Claude Code · dev \+1 · / }),
    ).toBeInTheDocument();
    expect(within(dialog).getAllByRole("button", { name: / checked$/ })).toHaveLength(2);

    await user.click(within(dialog).getByRole("button", { name: "Load more" }));
    expect(askedSessions()[1]).toMatchObject({ cursor: "c2", namespace: "code-app" });

    await user.click(within(dialog).getByRole("button", { name: "Repositories" }));
    await user.click(must(document.querySelector<HTMLElement>('[cui-select-item][data-value="all"]'), "all"));
    await waitFor(() => expect(askedSessions().at(-1)).toEqual({ org: "dev", namespace: "", since_days: 28 }));
    expect(
      await within(dialog).findByRole("button", { name: /^you · Claude Code · acme\/app @ main · / }),
    ).toBeInTheDocument();
  });

  it("filters the loaded sessions by person or branch without a read", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([own, other]));
    const dialog = await openDialog(user);
    await within(dialog).findByRole("button", { name: /^you · / });
    await user.type(within(dialog).getByRole("textbox", { name: "Filter by person or branch" }), "DEV");
    expect(within(dialog).queryByRole("button", { name: /^you · / })).toBeNull();
    expect(within(dialog).getByRole("button", { name: /^lee@acme\.dev · / })).toBeInTheDocument();
    await user.clear(within(dialog).getByRole("textbox", { name: "Filter by person or branch" }));
    await user.type(within(dialog).getByRole("textbox", { name: "Filter by person or branch" }), "nobody");
    expect(within(dialog).getByText("No loaded session matches; load more or paste a session id.")).toBeInTheDocument();
    expect(askedSessions()).toHaveLength(1);
  });

  it("compares with a picked session and widens the window to reach its start", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([own, other]));
    const dialog = await openDialog(user);
    await user.click(await within(dialog).findByRole("button", { name: /^lee@acme\.dev · / }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(window.location.search).toBe(`?session=${SESSION}&compare=sess-lee-0010&hours=937`);
    await waitFor(() =>
      expect(askedTimeline().at(-1)).toMatchObject({ compare_with: "sess-lee-0010", since_hours: 937 }),
    );
    // 937 hours read as whole days, rounded down.
    expect(
      await screen.findByText(
        "No step of sess-lee-001 is recorded in the repositories you can read in the last 39 days, so nothing is compared.",
      ),
    ).toBeInTheDocument();
  });

  it("refuses a pasted id the timeline would refuse, and compares with a good one", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([]));
    const dialog = await openDialog(user);
    expect(
      await within(dialog).findByText("No other session in the last 28 days; paste a session id."),
    ).toBeInTheDocument();
    const field = within(dialog).getByRole("textbox", { name: "Session id" });
    await user.type(field, "not a session");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    expect(field).toHaveAccessibleDescription(
      "A session id is 1 to 128 letters, digits, underscores, dots, colons or hyphens.",
    );
    await user.clear(field);
    await user.type(field, "sess-pasted-1");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    expect(window.location.search).toBe(`?session=${SESSION}&compare=sess-pasted-1`);
  });

  it("clears a failed Load more once the next one loads", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions)
      .mockResolvedValueOnce(sessionsPage([own], { next_cursor: "c2" }))
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockResolvedValueOnce(sessionsPage([other]));
    const dialog = await openDialog(user);
    await user.click(await within(dialog).findByRole("button", { name: "Load more" }));
    expect(await within(dialog).findByText(/^Couldn't load more sessions: /)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Load more" }));
    expect(await within(dialog).findByRole("button", { name: /^lee@acme\.dev · / })).toBeInTheDocument();
    expect(within(dialog).queryByText(/^Couldn't load more sessions: /)).toBeNull();
  });

  it("offers the pasted id when the sessions cannot be read", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    const dialog = await openDialog(user);
    expect(
      await within(dialog).findByText(/^Paste a session id instead; couldn't load sessions: /),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole("textbox", { name: "Session id" })).toBeInTheDocument();
  });
});

describe("the memory steps and the cost", () => {
  // Nine answers: the first before any code step, the second in the second of the first
  // follow-up, and seven after the last code step.
  const first = memoryRead({
    ts: at(-30),
    request_id: "req-first",
    items: [
      servedMemory("acme/ch-port", { pinned: true, used: true }),
      servedMemory("acme/deploy-freeze", { since: "changed" }),
      servedMemory("acme/token-ttl", { since: "deleted", misled: true, namespace: "platform" }),
      servedMemory("acme/retry-limits"),
    ],
  });
  const shared = memoryRead({
    ts: at(12 * 60 + 4),
    request_id: "req-shared",
    trigger: "file",
    cause: "src/api/auth.py",
    items: [servedMemory("acme/auth-owner")],
  });
  const later = Array.from({ length: 7 }, (_, i) =>
    memoryRead({
      ts: at(3600 + i),
      request_id: `req-later-${i}`,
      trigger: "agent_search",
      items: [servedMemory(`acme/later-${i}`)],
    }),
  );
  const READS = [first, shared, ...later];
  const names = () => rows(steps()).map((r) => head(r).dataset.step?.replace(/^m/, ""));
  const row = (name: string) =>
    must(
      rows(steps()).find((r) => head(r).dataset.step?.startsWith(name)),
      name,
    );
  const kinds = () => screen.getByRole("group", { name: "Steps shown" });
  const pressed = () => within(kinds()).getByRole("button", { pressed: true }).textContent;
  const kindsSaid = () =>
    within(kinds())
      .getAllByRole("button")
      .map((b) => b.textContent);

  /** The page with the drawer App.tsx draws over it. */
  function Shell() {
    const key = useStore((s) => s.inspectedMemoryKey);
    return (
      <main id="main">
        <SessionTimelinePage org="dev" session={SESSION} repos={[MAIN]} />
        {key && (
          <MemoryInspector
            identity={{ org: "dev", namespace: "team", agent: "*" }}
            memoryKey={key}
            onClose={() => useStore.getState().inspect(null)}
            onChanged={() => useStore.getState().bumpMemoriesVersion()}
          />
        )}
      </main>
    );
  }

  beforeEach(() => {
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS));
    vi.mocked(isAuthDisabled).mockReset().mockReturnValue(false);
    vi.mocked(toast).mockReset();
    vi.mocked(getMemory).mockReset().mockResolvedValue({
      found: true,
      memory_id: "m-1",
      value: "port 9440",
      version: 3,
      status: "active",
      memory_type: "fact",
      confidence: 0.9,
      pinned: false,
      created_at: "2026-12-01T10:00:00Z",
    });
    vi.mocked(recordMemoryOutcome).mockReset().mockResolvedValue({ recorded: true, quarantined: false });
    useStore.setState({
      inspectedMemoryKey: null,
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      whoami: { authenticated: false, subject: "", org: "dev", roles: [], namespaces: [] },
    });
  });

  it("sits between the code steps in time order, with the counts of both", async () => {
    const { container } = show();
    await screen.findByText("13 steps · 12 memories served", { exact: false });
    expect(vi.mocked(sessionReceipt).mock.calls[0][0]).toEqual({ org: "dev", session_id: SESSION, since_hours: 720 });
    expect(names().slice(0, 6)).toEqual(["req-first", "c0", "c1", "req-shared", "c2", "c3"]);
    expect(kindsSaid()).toEqual(["All 13", "Code 4", "Memory 9"]);
    expect(pressed()).toBe("All 13");
    expect(
      screen.getByText("What Loom served and what the code hook checked in this session, in order."),
    ).toBeInTheDocument();
    // Times count from the earlier start of the two reads.
    expect(head(row("c0")).querySelector("time [aria-hidden]")?.textContent).toBe("+0:30");
    expect(screen.getByText("Cost $4.16: agent model $4.12, Loom $0.04.")).toBeInTheDocument();

    const closed = row("mreq-first");
    expect(head(closed)).toHaveTextContent("At the start of the session");
    expect(head(closed)).toHaveTextContent("acme/ch-port, acme/deploy-freeze, acme/token-ttl, acme/retry-limits");
    expect(closed).toHaveTextContent("4 memories1 used1 misled1 changed since1 deleted since");
    expect(head(row("mreq-shared"))).toHaveTextContent("Because the agent opened auth.py");
    expect(row("mreq-shared")).toHaveTextContent(/1 memory$/);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("opens a memory step on each memory: what it is, what became of it, what was reported", async () => {
    const user = userEvent.setup();
    const { container } = show();
    await screen.findByText("13 steps", { exact: false });
    await user.click(head(row("mreq-first")));
    const items = within(row("mreq-first")).getAllByRole("listitem");
    expect(items.map((li) => li.textContent)).toEqual([
      "acme/ch-portteampinnedused",
      "acme/deploy-freezeteamchanged since",
      "acme/token-ttlplatformdeleted sincemisled",
      "acme/retry-limitsteam",
    ]);
    expect(within(row("mreq-first")).getByText("No signal on the other 2.")).toBeInTheDocument();
    expect(row("mreq-first")).not.toHaveTextContent("Order within this second");

    await user.click(head(row("mreq-shared")));
    expect(within(row("mreq-shared")).getByText("src/api/auth.py")).toBeInTheDocument();
    expect(within(row("mreq-shared")).getByText("Order within this second is not recorded.")).toBeInTheDocument();
    expect(within(row("mreq-shared")).getByText("No signal on this one.")).toBeInTheDocument();
    await user.click(head(row("c2")));
    expect(within(row("c2")).getByText("Order within this second is not recorded.")).toBeInTheDocument();
    await user.click(head(row("c1")));
    expect(row("c1")).not.toHaveTextContent("Order within this second");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("Memory lists all nine past Load more", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2" }),
    );
    show();
    // The answers after the last loaded code step wait for the next page.
    expect(await screen.findByText("3 of 13 steps")).toBeInTheDocument();
    expect(names()).toEqual(["req-first", "c0", "c1"]);
    await user.click(within(kinds()).getByRole("button", { name: "Memory 9" }));
    expect(rows(steps())).toHaveLength(9);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    await user.click(within(kinds()).getByRole("button", { name: "Code 4" }));
    expect(names()).toEqual(["c0", "c1"]);
    expect(screen.getByText("2 of 4 steps")).toBeInTheDocument();
  });

  it("Load more focuses the first new row, a memory row too", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2" }))
      .mockResolvedValueOnce(timeline(STEPS.slice(2), { total_steps: 4 }));
    show();
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(rows(steps())).toHaveLength(13));
    expect(head(row("mreq-shared"))).toHaveFocus();
  });

  it("the toggle is in the address", async () => {
    const user = userEvent.setup();
    show(`/repositories?session=${SESSION}&show=memory`);
    await screen.findByText("13 steps", { exact: false });
    expect(pressed()).toBe("Memory 9");
    await user.click(within(kinds()).getByRole("button", { name: "Code 4" }));
    expect(window.location.search).toBe(`?session=${SESSION}&show=code`);
    await user.click(within(kinds()).getByRole("button", { name: "All 13" }));
    expect(window.location.search).toBe(`?session=${SESSION}`);
    expect(rows(steps())).toHaveLength(13);
  });

  it("a session with no code step opens on Memory, and offers no Compare without a code step", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([]));
    show();
    await screen.findByText("9 steps · 12 memories served", { exact: false });
    expect(pressed()).toBe("Memory 9");
    expect(rows(steps())).toHaveLength(9);
    expect(screen.queryByText("No code lookups to show")).toBeNull();
    expect(screen.queryByRole("button", { name: "Compare with…" })).toBeNull();
    expect(window.location.search).toBe(`?session=${SESSION}`);
  });

  it("the default view does not change after a click", async () => {
    const user = userEvent.setup();
    const code = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline).mockReturnValue(code.promise);
    show();
    await screen.findByText("Loading the code steps", {}, { timeout: 2500 });
    expect(kindsSaid()).toEqual(["All", "Code", "Memory 9"]);
    await user.click(head(row("mreq-first")));
    await code.land(timeline([]));
    expect(kindsSaid()).toEqual(["All 9", "Code 0", "Memory 9"]);
    expect(pressed()).toBe("All 9");
    expect(head(row("mreq-first"))).toHaveAttribute("aria-expanded", "true");
  });

  /** jsdom has no layout: a row is 73 px, in the order of the list. */
  const layOut = () =>
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
      const place = [...(document.getElementById("session-steps")?.children ?? [])].indexOf(this);
      const top = place < 0 ? 0 : place * 73 - must(document.getElementById("main"), "main").scrollTop;
      return new DOMRect(0, top, 100, place < 0 ? 0 : 73);
    });

  it("a late half does not move the focused row", async () => {
    const user = userEvent.setup();
    const late = pending<SessionReceipt>();
    vi.mocked(sessionReceipt).mockReturnValue(late.promise);
    layOut();
    window.history.replaceState(null, "", `/repositories?session=${SESSION}`);
    render(<Shell />);
    expect(screen.getByText("Reading the cost…")).toBeInTheDocument();
    await screen.findByText("Loading the memory steps", {}, { timeout: 2500 });
    expect(rows(steps())).toHaveLength(4);
    await user.click(head(row("c1")));
    const main = must(document.getElementById("main"), "main");
    main.scrollTop = 100;
    const focused = head(row("c1"));
    await late.land(receiptOf(READS));
    expect(names().slice(0, 3)).toEqual(["req-first", "c0", "c1"]);
    expect(focused).toHaveFocus();
    expect(focused).toHaveAttribute("aria-expanded", "true");
    // One row landed above the first row on screen.
    expect(main.scrollTop).toBe(173);
    expect(screen.getByText("9 memory steps added.")).toHaveAttribute("role", "status");
    expect(screen.queryByText("Loading the memory steps")).toBeNull();
  });

  it("late code steps take no memory row off the list", async () => {
    const user = userEvent.setup();
    const late = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline)
      .mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce(timeline(STEPS.slice(2, 3), { total_steps: 4, next_cursor: "c3" }));
    layOut();
    window.history.replaceState(null, "", `/repositories?session=${SESSION}`);
    render(<Shell />);
    await screen.findByText("Loading the code steps", {}, { timeout: 2500 });
    await user.click(head(row("mreq-later-3")));
    const main = must(document.getElementById("main"), "main");
    main.scrollTop = 100;
    const focused = head(row("mreq-later-3"));
    await late.land(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2" }));
    const after = Array.from({ length: 7 }, (_, i) => `req-later-${i}`);
    expect(names()).toEqual(["req-first", "c0", "c1", "req-shared", ...after]);
    expect(focused).toHaveFocus();
    expect(focused).toHaveAttribute("aria-expanded", "true");
    // Two rows landed above the first row on screen.
    expect(main.scrollTop).toBe(246);
    expect(screen.getByText("2 code steps added.")).toHaveAttribute("role", "status");
    // The next page lands among them, and a list the reader comes back to waits for the rest.
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(names()).toEqual(["req-first", "c0", "c1", "req-shared", "c2", ...after]));
    expect(head(row("mreq-later-3"))).toHaveAttribute("aria-expanded", "true");
    await user.click(within(kinds()).getByRole("button", { name: "Memory 9" }));
    await user.click(within(kinds()).getByRole("button", { name: "All 13" }));
    expect(names()).toEqual(["req-first", "c0", "c1", "req-shared", "c2"]);
  });

  /** 250 answers, one a second from the session's start: all before the third code step. */
  const many = Array.from({ length: 250 }, (_, i) => memoryRead({ ts: at(i), request_id: `req-${i}` }));

  it("draws 200 memory steps at first, and more at each Show more", async () => {
    const user = userEvent.setup();
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(many));
    show();
    // The steps after the 200th memory step wait with it.
    expect(await screen.findByText("202 of 254 steps")).toBeInTheDocument();
    expect(names().slice(-2)).toEqual(["req-198", "req-199"]);
    await user.click(within(kinds()).getByRole("button", { name: "Memory 250" }));
    expect(screen.getByText("200 of 250 steps")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(rows(steps())).toHaveLength(250);
    expect(head(row("mreq-200"))).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    await user.click(within(kinds()).getByRole("button", { name: "All 254" }));
    expect(rows(steps())).toHaveLength(254);
    expect(names().slice(-2)).toEqual(["c2", "c3"]);
  });

  /** The page on its code steps, what the reader does there, and then the late memory steps. */
  const landLate = async (reads: MemoryRead[], reader: () => void) => {
    const late = pending<SessionReceipt>();
    vi.mocked(sessionReceipt).mockReturnValue(late.promise);
    layOut();
    window.history.replaceState(null, "", `/repositories?session=${SESSION}`);
    render(<Shell />);
    await screen.findByText("Loading the memory steps", {}, { timeout: 2500 });
    act(reader);
    await late.land(receiptOf(reads));
  };
  const scrollToRow = (n: number) => {
    must(document.getElementById("main"), "main").scrollTop = n * 73;
  };

  it.each<[at: string, go: (last: HTMLElement) => void, drawn: number]>([
    // The first code step, the memory step of its second, 200 more and the code step among them.
    ["at the top", () => {}, 203],
    [
      "with the last code step open",
      (last) => {
        last.click();
        last.blur();
      },
      254,
    ],
    ["with the focus on the last code step", (last) => last.focus(), 254],
    ["scrolled to the last code step", () => scrollToRow(3), 254],
  ])("late memory steps are drawn as far as the reader is: %s", async (_, go, drawn) => {
    await landLate(many, () => go(head(row("c3"))));
    expect(rows(steps())).toHaveLength(drawn);
    expect(names().includes("c3")).toBe(drawn === 254);
    expect(screen.queryAllByRole("button", { name: "Show more" })).toHaveLength(drawn === 254 ? 0 : 1);
  });

  it.each<[at: string, go: () => void]>([
    ["the first on screen", () => scrollToRow(2)],
    ["the focused one", () => head(row("c2")).focus()],
  ])("late memory steps take no row from under the one the reader is at: %s", async (_, go) => {
    // 250 before the third code step, which is past the 200 of a first page, and 5 after it.
    const after = Array.from({ length: 5 }, (_, i) => memoryRead({ ts: at(725 + i), request_id: `req-after-${i}` }));
    await landLate([...many, ...after], go);
    expect(names().slice(-7)).toEqual(["c2", ...after.map((r) => r.request_id), "c3"]);
  });

  it("late code steps draw no more memory steps, and Show more keeps the focus", async () => {
    const late = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline).mockReturnValue(late.promise);
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(many));
    show();
    const button = await screen.findByRole("button", { name: "Show more" }, { timeout: 2500 });
    act(() => button.focus());
    await late.land(timeline(STEPS));
    expect(screen.getByText("202 of 254 steps")).toBeInTheDocument();
    expect(button).toHaveFocus();
  });

  it("Show more in Memory waits for no page of code steps", async () => {
    const user = userEvent.setup();
    const page = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2" }))
      .mockReturnValueOnce(page.promise);
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(many));
    show();
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    await user.click(within(kinds()).getByRole("button", { name: "Memory 250" }));
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(rows(steps())).toHaveLength(250);
    expect(head(row("mreq-200"))).toHaveFocus();
    await page.land(timeline(STEPS.slice(2), { total_steps: 4 }));
    expect(head(row("mreq-200"))).toHaveFocus();
  });

  it("a page of code steps that lands under Memory adds no row there", async () => {
    const user = userEvent.setup();
    const page = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2" }))
      .mockReturnValueOnce(page.promise);
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(many));
    show();
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    await user.click(within(kinds()).getByRole("button", { name: "Memory 250" }));
    await page.land(timeline(STEPS.slice(2), { total_steps: 4 }));
    expect(rows(steps())).toHaveLength(200);
    await user.click(within(kinds()).getByRole("button", { name: "Code 4" }));
    expect(names()).toEqual(["c0", "c1", "c2", "c3"]);
  });

  it("a half that lands under the other kind is not said to be added", async () => {
    const user = userEvent.setup();
    const late = pending<SessionReceipt>();
    vi.mocked(sessionReceipt).mockReturnValue(late.promise);
    show();
    await screen.findByText("Loading the memory steps", {}, { timeout: 2500 });
    await user.click(within(kinds()).getByRole("button", { name: "Code 4" }));
    await late.land(receiptOf(READS));
    expect(kindsSaid()).toEqual(["All 13", "Code 4", "Memory 9"]);
    expect(rows(steps())).toHaveLength(4);
    expect(screen.queryByText(/ steps added\.$/)).toBeNull();
  });

  it("a failed Load more is said where Load more is", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2" }))
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    show();
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText(/^Couldn't load more steps: /)).toBeInTheDocument();
    await user.click(within(kinds()).getByRole("button", { name: "Memory 9" }));
    expect(screen.queryByText(/^Couldn't load more steps: /)).toBeNull();
  });

  it("a re-read that lacks a half keeps the one on screen", async () => {
    const user = userEvent.setup();
    const cost = "Cost $4.16: agent model $4.12, Loom $0.04.";
    const cut = { receipts_on: true, kept_since: null, truncated: true, starts_before: false };
    vi.mocked(sessionReceipt).mockResolvedValueOnce(
      receiptOf(READS, { coverage: cut, totals: { reads: 9, memories: 5000 } }),
    );
    show();
    await screen.findByText("13 steps", { exact: false });
    await user.click(head(row("mreq-first")));
    vi.mocked(sessionReceipt).mockResolvedValueOnce(receiptOf([], { reads: null, totals: null }));
    act(() => useStore.getState().bumpMemoriesVersion());
    expect(await screen.findByText("Showing the last read; couldn't refresh the memory steps.")).toBeInTheDocument();
    expect(kindsSaid()).toEqual(["All 13", "Code 4", "Memory 9"]);
    expect(head(row("mreq-first"))).toHaveFocus();
    // With what the kept half says of itself: that it is cut, and when it began.
    expect(screen.getByText("More than 5,000 memories.")).toBeInTheDocument();
    expect(head(row("c0")).querySelector("time [aria-hidden]")?.textContent).toBe("+0:30");
    expect(screen.getByText(cost)).toBeInTheDocument();
    vi.mocked(sessionReceipt).mockResolvedValueOnce(receiptOf(READS.slice(0, 8), { cost: null }));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Showing the last read; couldn't refresh the cost.")).toBeInTheDocument();
    expect(kindsSaid()).toEqual(["All 12", "Code 4", "Memory 8"]);
    expect(screen.getByText(cost)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByText("13 steps", { exact: false });
    expect(screen.queryByText(/^Showing the last read/)).toBeNull();
  });

  it("a failed re-read names only the halves on screen", async () => {
    const refreshed = async (receipt: SessionReceipt) => {
      vi.mocked(sessionReceipt)
        .mockResolvedValueOnce(receipt)
        .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
      show();
      await screen.findByRole("group", { name: "Steps shown" });
      act(() => useStore.getState().bumpMemoriesVersion());
      await waitFor(() => expect(sessionReceipt).toHaveBeenCalledTimes(2));
      const said = (await screen.findByText(/^Showing the last read; /)).textContent;
      cleanup();
      vi.mocked(sessionReceipt).mockClear();
      return said;
    };
    expect(await refreshed(receiptOf(READS))).toMatch(/refresh the memory steps and the cost: /);
    expect(await refreshed(receiptOf(READS, { cost: null }))).toMatch(/refresh the memory steps: /);
    expect(await refreshed(receiptOf([], { reads: null, totals: null }))).toMatch(/refresh the cost: /);
    // That the reader sees nothing of the session is an answer about both.
    expect(await refreshed(noReceipt())).toMatch(/refresh the memory steps and the cost: /);
  });

  it("says that a half is being read again", async () => {
    const user = userEvent.setup();
    const again = pending<SessionReceipt>();
    vi.mocked(sessionReceipt)
      .mockResolvedValueOnce(receiptOf(READS, { cost: null }))
      .mockReturnValueOnce(again.promise);
    show();
    await user.click(await screen.findByRole("button", { name: "Try again" }));
    expect(screen.getByText("Reading the cost…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    await again.land(receiptOf([], { reads: null, totals: null, cost: null }));
    expect(screen.getByText("Couldn't read what this session cost.")).toBeInTheDocument();
    cleanup();

    const steps = pending<SessionReceipt>();
    vi.mocked(sessionReceipt)
      .mockResolvedValueOnce(receiptOf([], { reads: null, totals: null }))
      .mockReturnValueOnce(steps.promise);
    show();
    await screen.findByText("Couldn't load the memory steps.");
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Loading the memory steps")).toBeInTheDocument();
    expect(screen.queryByText("Couldn't load the memory steps.")).toBeNull();
    await steps.land(receiptOf(READS));
    expect(screen.getByText("9 memory steps added.")).toBeInTheDocument();
  });

  it("a wider window reads a failed receipt again, and says that it is being read", async () => {
    const user = userEvent.setup();
    const again = pending<SessionReceipt>();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([]));
    vi.mocked(sessionReceipt)
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockReturnValueOnce(again.promise);
    show();
    expect(await screen.findByText(/^Couldn't load the memory steps: /)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Look back 180 days" }));
    expect(await screen.findByText("Loading the memory steps")).toBeInTheDocument();
    expect(screen.getByText("Reading the cost…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    await again.land(receiptOf(READS));
    expect(screen.getByText("9 memory steps added.")).toBeInTheDocument();
    expect(rows(steps())).toHaveLength(9);
  });

  // Fails when the reads of 30 days sit beside the code steps of 180, as if both were whole.
  it.each<[string, () => Promise<SessionReceipt>]>([
    ["lacks the memory steps", async () => receiptOf([], { reads: null, totals: null })],
    ["fails", () => Promise.reject(new ApiError({ status: 500, message: "boom" }))],
  ])("a read of a wider window that %s leaves no memory step of the narrower one", async (_, wider) => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValueOnce(timeline([]));
    vi.mocked(sessionReceipt).mockResolvedValueOnce(receiptOf(READS)).mockImplementationOnce(wider);
    show();
    await user.click(await screen.findByRole("button", { name: "Code 0" }));
    await user.click(screen.getByRole("button", { name: "Look back 180 days" }));
    expect(await screen.findByText(/^Couldn't load the memory steps/)).toBeInTheDocument();
    await waitFor(() => expect(kindsSaid()).toEqual(["All", "Code 4", "Memory"]));
    expect(screen.queryByText(/^Showing the last read/)).toBeNull();
  });

  it("a change in the drawer after a failed re-read drops the failure and keeps the receipt", async () => {
    const again = pending<SessionReceipt>();
    vi.mocked(sessionReceipt)
      .mockResolvedValueOnce(receiptOf(READS))
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockReturnValueOnce(again.promise);
    show();
    await screen.findByText("13 steps", { exact: false });
    act(() => useStore.getState().bumpMemoriesVersion());
    await screen.findByText(/^Showing the last read; /);
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(screen.queryByText(/^Showing the last read; /)).toBeNull());
    expect(sessionReceipt).toHaveBeenCalledTimes(3);
    expect(kindsSaid()).toEqual(["All 13", "Code 4", "Memory 9"]);
    expect(rows(steps())).toHaveLength(13);
    expect(screen.getByText("Cost $4.16: agent model $4.12, Loom $0.04.")).toBeInTheDocument();
    await again.land(receiptOf(READS.slice(0, 8)));
    expect(kindsSaid()).toEqual(["All 12", "Code 4", "Memory 8"]);
  });

  it("Try again drops the failure of a re-read that an older server refused", async () => {
    const user = userEvent.setup();
    vi.mocked(sessionReceipt)
      .mockResolvedValueOnce(receiptOf(READS))
      .mockRejectedValueOnce(absent())
      .mockReturnValueOnce(pending<SessionReceipt>().promise);
    show();
    await screen.findByText("13 steps", { exact: false });
    act(() => useStore.getState().bumpMemoriesVersion());
    await screen.findByText(/^Showing the last read; /);
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByText(/^Showing the last read; /)).toBeNull());
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(sessionReceipt).toHaveBeenCalledTimes(3);
    expect(rows(steps())).toHaveLength(13);
  });

  it("is the person's the code steps name, whoever else called in it", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline(STEPS, { own: false, actor: "alice", unattributed: [lane] }),
    );
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { own: true }));
    show();
    const count = await screen.findByText("13 steps", { exact: false });
    expect(count).not.toHaveTextContent("your session");
    expect(screen.getByText("alice")).toBeInTheDocument();
    expect(
      screen.getByText("You see this session as a maintainer of the repositories it touched."),
    ).toBeInTheDocument();
    expect(await tipOf(screen.getByRole("button", { name: "About Session unknown" }))).toMatch(/^alice made these /);
  });

  it("is nobody's by name when no code step says whose, though the reader called in it", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([], { actor: "", client: "" }));
    show();
    expect(await screen.findByText("9 steps", { exact: false })).not.toHaveTextContent("your session");
    cleanup();
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([]));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText(/^You see no memory step of this session\. /)).toBeInTheDocument();
    expect(screen.queryByText("Loom served no memory in this session.")).toBeNull();
  });

  it("says that a client whose calls name no session has some that are not listed", async () => {
    const unlisted = "Memory calls that named no session are not listed.";
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { own: true, client: "codex" }));
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([], { client: "codex" }));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText(unlisted)).toBeInTheDocument();
    expect(screen.queryByText("Loom served no memory in this session.")).toBeNull();
    cleanup();

    // Beside the memories its hooks were served, and whose steps a reader of another's session sees.
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { client: "codex" }));
    show();
    expect(await screen.findByText(unlisted)).toBeInTheDocument();
    cleanup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { client: "codex" }));
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([], { client: "codex" }));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText(/^You see no memory step of this session\. /)).toBeInTheDocument();
    expect(screen.getByText(unlisted)).toBeInTheDocument();
    cleanup();

    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS));
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS));
    show();
    await screen.findByText("13 steps", { exact: false });
    expect(screen.queryByText(unlisted)).toBeNull();
  });

  it("does not say that nothing was served in a session whose memory steps the reader may not see", async () => {
    const user = userEvent.setup();
    const whose = "You see those of your own calls; an administrator of the memory's namespace sees everyone's.";
    vi.mocked(sessionReceipt).mockResolvedValue(noReceipt());
    show();
    expect(await screen.findByText("4 code steps", { exact: false })).toBeInTheDocument();
    expect(kindsSaid()).toEqual(["All", "Code 4", "Memory"]);
    await user.click(within(kinds()).getByRole("button", { name: "Memory" }));
    expect(screen.getByText(`You see no memory step or cost of this session. ${whose}`)).toBeInTheDocument();
    cleanup();

    // The cost of the repository is a maintainer's to see, the memory's namespace is not.
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([], { own: false }));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText(`You see no memory step of this session. ${whose}`)).toBeInTheDocument();
  });

  it("with sign-in off, says that nothing was served and names no one else who sees more", async () => {
    vi.mocked(isAuthDisabled).mockReturnValue(true);
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { own: false, actor: "-" }));
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([], { own: false }));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText("Loom served no memory in this session.")).toBeInTheDocument();
    cleanup();

    vi.mocked(sessionReceipt).mockResolvedValue(noReceipt());
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText("You see no memory step or cost of this session.")).toBeInTheDocument();
  });

  it("each half fails alone and is retried alone", async () => {
    const user = userEvent.setup();
    vi.mocked(sessionReceipt).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    show();
    expect(await screen.findByText(/^Couldn't load the memory steps: /)).toBeInTheDocument();
    expect(screen.getByText("Couldn't read what this session cost.")).toBeInTheDocument();
    expect(names()).toEqual(["c0", "c1", "c2", "c3"]);
    expect(kindsSaid()).toEqual(["All", "Code 4", "Memory"]);
    await user.click(screen.getAllByRole("button", { name: "Try again" })[1]);
    await screen.findByText("13 steps", { exact: false });
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(askedTimeline()).toHaveLength(1);
    cleanup();

    vi.mocked(codeSessionTimeline).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    vi.mocked(sessionReceipt).mockClear();
    show();
    expect(await screen.findByText(/^Couldn't load the code steps: /)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(pressed()).toBe("All");
    expect(rows(steps())).toHaveLength(9);
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByText("13 steps", { exact: false });
    expect(sessionReceipt).toHaveBeenCalledTimes(1);
  });

  it("says which half an answer lacks, and keeps the other", async () => {
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([], { reads: null, totals: null }));
    show();
    expect(await screen.findByText("Couldn't load the memory steps.")).toBeInTheDocument();
    expect(screen.getByText("Cost $4.16: agent model $4.12, Loom $0.04.")).toBeInTheDocument();
    cleanup();
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { cost: null }));
    show();
    expect(await screen.findByText("Couldn't read what this session cost.")).toBeInTheDocument();
    expect(rows(steps())).toHaveLength(13);
  });

  it("code intelligence off has no Try again", async () => {
    vi.mocked(codeSessionTimeline).mockRejectedValue(absent());
    show();
    expect(await screen.findByText("Code steps are not recorded on this server.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(pressed()).toBe("Memory 9");
    expect(kindsSaid()).toEqual(["All", "Code", "Memory 9"]);
    cleanup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([], { empty_reason: "trace_log_off" }));
    show();
    expect(await screen.findByText("Code steps are not recorded on this server.")).toBeInTheDocument();
    expect(rows(steps())).toHaveLength(9);
  });

  it("code intelligence off and no memory step to see says both, and looks further back", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockRejectedValue(absent());
    vi.mocked(sessionReceipt).mockResolvedValue(noReceipt());
    show();
    expect(await screen.findByText("Code lookups are not recorded here")).toBeInTheDocument();
    expect(screen.getByText(/ You see no memory step or cost of this session\. /)).toBeInTheDocument();
    expect(screen.queryByText("No code lookups to show")).toBeNull();
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS));
    await user.click(screen.getByRole("button", { name: "Look back 180 days" }));
    expect(await screen.findByText("Code steps are not recorded on this server.")).toBeInTheDocument();
    expect(rows(steps())).toHaveLength(9);
  });

  it("says that nothing was served, and what the reads may lack", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { own: true }));
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([]));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText("Loom served no memory in this session.")).toBeInTheDocument();
    await user.click(within(kinds()).getByRole("button", { name: "All 4" }));
    expect(screen.queryByText("Loom served no memory in this session.")).toBeNull();
    cleanup();

    const coverage = { receipts_on: false, kept_since: "2026-11-12T00:00:00Z", truncated: true, starts_before: true };
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([], { coverage }));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(
      await screen.findByText("Memory reads are not recorded on this server. An operator can turn that on."),
    ).toBeInTheDocument();
    expect(screen.getByText("Memory reads before 12 November are no longer kept.")).toBeInTheDocument();
    expect(screen.getByText("The session began before what was read; earlier steps are missing.")).toBeInTheDocument();
    // What was not recorded or kept may have been served.
    expect(screen.queryByText("Loom served no memory in this session.")).toBeNull();
  });

  it("says that a session has more than was read, and which part when it is the memories", async () => {
    const coverage = { receipts_on: true, kept_since: null, truncated: true, starts_before: false };
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { coverage, totals: { reads: 9, memories: 5000 } }));
    show();
    expect(await screen.findByText("More than 5,000 memories.")).toBeInTheDocument();
    cleanup();

    // Of its namespaces or its runs.
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { own: true }));
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf([], { coverage }));
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(
      await screen.findByText("The session has more than was read, so these numbers may be too low."),
    ).toBeInTheDocument();
    expect(screen.queryByText("More than 5,000 memories.")).toBeNull();
    expect(screen.queryByText("Loom served no memory in this session.")).toBeNull();
  });

  it("shows the empty state of a session neither read knows", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([]));
    vi.mocked(sessionReceipt).mockResolvedValue(noReceipt());
    show();
    expect(await screen.findByText("No code lookups to show")).toBeInTheDocument();
    // With no toggle to find it under, the page itself says whose memory steps the reader sees.
    expect(screen.getByText(/ You see no memory step or cost of this session\. You see those of /)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Look back 180 days" })).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Steps shown" })).toBeNull();
    expect(screen.queryByText(/what this session cost|Reading the cost/)).toBeNull();
  });

  it("opens the cost by line, with what it leaves out", async () => {
    const user = userEvent.setup();
    const cost = sessionCost({ partial: ["subagents_not_counted"] });
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { cost }));
    const { container } = show();
    expect(
      await screen.findByText("At least $4.16: subagents are not counted. Agent model $4.12, Loom $0.04."),
    ).toBeInTheDocument();
    const details = screen.getByRole("button", { name: "Cost details" });
    expect(details).toHaveAttribute("aria-expanded", "false");
    await user.click(details);
    expect(details).toHaveAttribute("aria-expanded", "true");
    const table = screen.getByRole("table", { name: "What the session cost, in dollars and tokens" });
    expect(document.getElementById(must(details.getAttribute("aria-controls"), "its table"))).toContainElement(table);
    const cells = within(table)
      .getAllByRole("row")
      .map((r) => [...r.children].map((c) => c.textContent));
    expect(cells).toEqual([
      ["Part", "USD", "Input", "Output", "Embedding"],
      ["Agent model", "4.12", "1.2M", "38k", "-"],
      ["Loom requests", "0.01", "41k", "-", "9k"],
      ["Loom background estimate", "0.03", "88k", "6k", "-"],
      ["Total", "4.16", "1.3M", "44k", "9k"],
    ]);
    expect(screen.getByText("Partial: subagents are not counted.")).toBeInTheDocument();
    expect(screen.getByText(cost.shared_work_note)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("gives no total when the client reports no turns", async () => {
    const user = userEvent.setup();
    const cost = sessionCost({ agent_model: null, total: null, partial: ["no_agent_turns"] });
    // The receipt no longer knows the client: the code half names it, as on the page's badge.
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { client: "codex" }));
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { cost, client: "" }));
    show();
    expect(await screen.findByText("Loom $0.04. Codex does not report what its own model cost.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cost details" }));
    expect(screen.getByRole("row", { name: "Agent model not reported" })).toBeInTheDocument();
    expect(screen.queryByRole("rowheader", { name: "Total" })).toBeNull();
  });

  it("a running session says so twice", async () => {
    const cost = sessionCost({ partial: ["session_open"] });
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { cost, running: true }));
    show();
    expect(await screen.findByText(/^At least \$4\.16: the session is still running\. /)).toBeInTheDocument();
    expect(screen.getByText("Silent recalls are counted when the session ends.")).toBeInTheDocument();
  });

  it("says how often Loom stayed silent, and why", async () => {
    const silent = { total: 12, by_reason: { same_topic: 9, not_confident: 2, limit: 1 } };
    vi.mocked(sessionReceipt).mockResolvedValue(receiptOf(READS, { silent, silent_known: true }));
    show();
    expect(
      await screen.findByText(
        "Loom stayed silent 12 times: 9 on the same topic, 2 with no confident match, 1 past the limit of 4.",
      ),
    ).toBeInTheDocument();
  });

  it("a follow-up's link focuses its answer in All", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("13 steps", { exact: false });
    await user.click(head(row("c2")));
    await user.click(within(row("c2")).getByRole("button", { name: "the answer at +1:12" }));
    expect(head(row("c1"))).toHaveFocus();
    expect(head(row("c1"))).toHaveAttribute("aria-expanded", "true");
  });

  it("arrow keys cross both kinds of row", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("13 steps", { exact: false });
    act(() => head(row("mreq-first")).focus());
    await user.keyboard("{ArrowDown}");
    expect(head(row("c0"))).toHaveFocus();
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(head(row("mreq-shared"))).toHaveFocus();
    await user.keyboard("{ArrowUp}");
    expect(head(row("c1"))).toHaveFocus();
  });

  it("an older server shows the page of today", async () => {
    vi.mocked(sessionReceipt).mockRejectedValue(absent());
    show(`/repositories?session=${SESSION}&show=memory`);
    expect(await screen.findByText("4 steps", { exact: false })).toBeInTheDocument();
    const asToday = () => {
      expect(names()).toEqual(["c0", "c1", "c2", "c3"]);
      expect(screen.queryByRole("group", { name: "Steps shown" })).toBeNull();
      expect(screen.queryByText(/cost/i)).toBeNull();
      expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    };
    asToday();
    // Asked again, it is still that page while the answer is out.
    vi.mocked(sessionReceipt).mockReturnValue(pending<SessionReceipt>().promise);
    await act(async () => useStore.getState().bumpMemoriesVersion());
    expect(sessionReceipt).toHaveBeenCalledTimes(2);
    asToday();
  });

  it("closing the drawer returns the focus to the key", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", `/repositories?session=${SESSION}`);
    render(<Shell />);
    await screen.findByText("13 steps", { exact: false });
    await user.click(head(row("mreq-first")));
    const key = () => within(row("mreq-first")).getByRole("button", { name: "Open memory acme/ch-port" });
    await user.click(key());
    expect(await screen.findByText("port 9440")).toBeInTheDocument();
    // A change in the drawer reads the receipt again, and the row under it stays open.
    vi.mocked(sessionReceipt).mockResolvedValue(
      receiptOf([
        { ...first, items: [servedMemory("acme/ch-port", { since: "changed" }), ...first.items.slice(1)] },
        ...READS.slice(1),
      ]),
    );
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(row("mreq-first")).toHaveTextContent("2 changed since"));
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByText("port 9440")).toBeNull());
    expect(key()).toHaveFocus();
  });

  it.each([
    ["This helped", false, "Recorded as used."],
    ["This misled", true, "Recorded as misled. The memory is now rejected."],
  ])("a mark in the drawer says what it counts for: %s", async (action, quarantined, said) => {
    const user = userEvent.setup();
    vi.mocked(recordMemoryOutcome).mockResolvedValue({ recorded: true, quarantined });
    render(<Shell />);
    await screen.findByText("13 steps", { exact: false });
    const mark = async () => {
      await user.click(await screen.findByRole("button", { name: "More actions" }));
      await user.click(await screen.findByRole("menuitem", { name: action }));
    };
    await user.click(head(row("mreq-first")));
    await user.click(within(row("mreq-first")).getByRole("button", { name: "Open memory acme/ch-port" }));
    await mark();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        `${said} It counts for the memory; this session's steps show only what the agent reported.`,
        "ok",
      ),
    );
    // Opened from anywhere else, the mark is all there is to say.
    act(() => useStore.getState().inspect(null));
    act(() => useStore.getState().inspect("acme/ch-port", { agent: "*", namespace: "team" }));
    await mark();
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith(said, "ok"));
  });
});
