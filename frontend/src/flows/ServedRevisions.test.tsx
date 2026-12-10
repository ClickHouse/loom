import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  type MyNamespaceEntry,
  type RevisionRunsListedRun,
  type RevisionRunsResponse,
  type RevisionRunsRevision,
} from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { must } from "../test/must";
import { ServedRevisions, ServedRevisionsSection } from "./ServedRevisions";

// The served revisions of one item: a row for each revision the server lists, with the
// runs behind it. The server words every count and unknown; the section adds its states,
// one standing line and the two lines on the namespaces it read runs from.

const getRevisionRuns = vi.fn<typeof import("../api").getRevisionRuns>();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getRevisionRuns: (...args: Parameters<typeof actual.getRevisionRuns>) => getRevisionRuns(...args),
  };
});

// 2026-12-03 14:32:09 UTC and one second later, as epoch nanoseconds.
const V1 = "1796308329123456789";
const V2 = "1796308330123456789";
const WRITTEN = "2026-12-03T14:32:10.123Z";
const FIRST = "2026-12-04T09:00:00.000Z";
const LAST = "2026-12-05T10:00:00.000Z";
const STANDING = "A read with no record here may still have happened.";
const DAY_MS = 86_400_000;

const revision = (over: Partial<RevisionRunsRevision> = {}): RevisionRunsRevision => ({
  versions: [V2],
  written_at: WRITTEN,
  comparable: true,
  revision_recorded: true,
  first_served_at: FIRST,
  last_served_at: LAST,
  receipts: 9,
  unlabelled_receipts: 1,
  runs: 6,
  runs_readable: 6,
  grades: { pass: 3, fail: 1, ungraded: 2 },
  reported: 2,
  retrieved_only: 3,
  reliance_unknown: 1,
  runs_elsewhere: 0,
  runs_ambiguous: 0,
  reports: null,
  resolved_reports: null,
  flags: [],
  runs_listed: [],
  session_runs: 0,
  readers: 4,
  statement: "Written 2026-12-03 14:32:10. The record holds 9 reads of it by 4 readers. 6 runs read it.",
  ...over,
});

const answer = (revisions: RevisionRunsRevision[], over: Partial<RevisionRunsResponse> = {}): RevisionRunsResponse => ({
  found: true,
  kind: "memory",
  key: "deploy_window",
  since: "2026-11-10T00:00:00Z",
  until: "2026-12-10T00:00:00Z",
  revisions,
  revisions_total: revisions.length,
  truncated: false,
  statement: "The record holds reads of 1 revision of this memory from 2026-11-10 to 2026-12-10.",
  ...over,
});

const listed = (over: Partial<RevisionRunsListedRun> = {}): RevisionRunsListedRun => ({
  namespace: "team",
  run_id: "r-1",
  status: "completed",
  grade: "pass",
  grade_source: "ci",
  graded_at: "2026-12-05T11:00:00.000Z",
  duration_ms: 42_000,
  reported: true,
  ...over,
});

/** A namespace row of the signed-in person, as the app holds it. */
const mine = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});
/** `n` other namespaces the person can read, named so they sort as numbered. */
const others = (n: number) => Array.from({ length: n }, (_, i) => mine(`ns-${String(i).padStart(3, "0")}`));

/** Signs in a viewer of `team` who also reads `rows`. */
function signIn(rows: MyNamespaceEntry[] = []) {
  useStore.setState({
    authed: true,
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["viewer"], namespaces: ["team"] },
    myNamespaces: [mine("team"), ...rows],
  });
  resetNamespaceRoleCache();
}

const show = (props: Partial<Parameters<typeof ServedRevisions>[0]> = {}) =>
  render(<ServedRevisions namespace="team" kind="memory" itemKey="deploy_window" {...props} />);

const table = () => screen.findByRole("table", { name: "Served revisions" });
/** The table's rows as text: the header, then two rows a revision. */
const rowTexts = async () =>
  within(await table())
    .getAllByRole("row")
    .map((row) => row.textContent ?? "");
/** What the nth read sent. */
const sent = (n: number) => must(getRevisionRuns.mock.calls[n], `read ${n}`)[1];
const refusal = (status: number, message: string) => new ApiError({ status, message });

describe("ServedRevisions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    signIn();
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, myNamespaces: null, whoami: null });
  });

  // Fails when a revision's row lacks its versions, its write time, a served time, its
  // runs, a grade count or its readers, or a document shows a Written column.
  it("lists revisions with their runs, grades and write time", async () => {
    getRevisionRuns.mockResolvedValue(answer([revision({ versions: [V1, V2] })]));
    const { container } = show();
    const rows = within(await table()).getAllByRole("row");
    expect(rows[0].textContent).toBe("VersionsWrittenFirst servedLast servedRunsGradesRelianceReaders");
    const cells = within(rows[1]).getAllByRole("cell");
    expect(within(rows[1]).getByRole("rowheader").textContent).toBe(`${V1}, ${V2}`);
    const times = [...rows[1].querySelectorAll("time")].map((t) => t.dateTime);
    expect(times).toEqual([WRITTEN, FIRST, LAST]);
    expect(cells.map((c) => c.textContent).slice(3)).toEqual([
      "6",
      "Pass 3Fail 1Ungraded 2",
      "Reported 2Retrieved only 3Unknown 1",
      "4",
    ]);
    // One read, of the item in its namespace, over the 30 days the control opens on.
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    expect(getRevisionRuns.mock.calls[0][0]).toEqual({ org: "dev", namespace: "team" });
    expect(sent(0)).toMatchObject({ kind: "memory", key: "deploy_window", runNamespaces: [] });
    expect(Date.now() - Date.parse(sent(0).since)).toBeGreaterThanOrEqual(30 * DAY_MS);
    expect(Date.now() - Date.parse(sent(0).since)).toBeLessThan(30 * DAY_MS + 60_000);
    expect(screen.getByText(STANDING)).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    // A document's version is a revision number: no write time, so no column for one.
    getRevisionRuns.mockResolvedValue(
      answer([revision({ versions: ["3"], written_at: null, reported: null, retrieved_only: null })], {
        kind: "document",
      }),
    );
    show({ kind: "document", itemKey: "docs://runbook" });
    expect((await rowTexts())[0]).toBe("VersionsFirst servedLast servedRunsGradesReaders");
    expect(sent(1)).toMatchObject({ kind: "document", key: "docs://runbook" });
  });

  // Fails when a sentence the server sent is not on the page, or the entry that holds the
  // reads with no recorded revision has no row.
  it("prints the server's statement for every unknown", async () => {
    const ELSEWHERE = "2 runs are not shown: their rows are in a namespace this call did not read.";
    const AMBIGUOUS = "1 run label matched a run in more than one namespace read.";
    const SESSIONS = "3 MCP sessions read it under the session's own run, which holds no grade.";
    const UNKNOWN = "1 run stored in another namespace cannot report relying on it.";
    const ANSWER = "The record holds reads of 1 revision of this memory. Some reads recorded no revision.";
    getRevisionRuns.mockResolvedValue(
      answer(
        [
          revision({ runs_elsewhere: 2, runs_ambiguous: 1, statement: `${ELSEWHERE} ${AMBIGUOUS}` }),
          revision({
            versions: [],
            written_at: null,
            comparable: false,
            revision_recorded: false,
            session_runs: 3,
            statement: `Reads whose revision was not recorded. ${SESSIONS} ${UNKNOWN}`,
          }),
        ],
        { statement: ANSWER },
      ),
    );
    show();
    const rows = await rowTexts();
    expect(screen.getByText(ANSWER)).toBeVisible();
    expect(rows[2]).toBe(`${ELSEWHERE} ${AMBIGUOUS}`);
    expect(rows[3]).toMatch(/^Revision not recorded—/);
    expect(rows[4]).toBe(`Reads whose revision was not recorded. ${SESSIONS} ${UNKNOWN}`);
    // The unrecorded entry is no revision a comparison could name, and says nothing of one.
    expect(screen.queryByText("It cannot be named in a comparison.")).toBeNull();
  });

  // Fails when a revision held by its content alone reads as a version, or lacks the hint.
  it("marks a revision that cannot be compared", async () => {
    getRevisionRuns.mockResolvedValue(
      answer([revision(), revision({ versions: [], written_at: null, comparable: false })]),
    );
    show();
    const rows = within(await table()).getAllByRole("row");
    expect(within(rows[1]).getByRole("rowheader").textContent).toBe(V2);
    expect(within(rows[3]).getByRole("rowheader").textContent).toBe(
      "No version recordedIt cannot be named in a comparison.",
    );
  });

  // Fails when a flag renders as a button or shows its code.
  it("shows flags as chips with the server's titles", async () => {
    const TITLE = "2 or more runs that read this revision were graded fail";
    getRevisionRuns.mockResolvedValue(answer([revision({ flags: [{ code: "repeated_failures", title: TITLE }] })]));
    const { container } = show();
    await table();
    const chip = screen.getByText(TITLE);
    expect(chip.closest("button, a")).toBeNull();
    expect(container.textContent).not.toContain("repeated_failures");
  });

  // Fails when a listed run is not a link to the run in the namespace that holds it, or
  // an id of the reports that name the revision or that it resolved is missing.
  it("links readable runs and shows report ids to an administrator", async () => {
    getRevisionRuns.mockResolvedValue(
      answer([
        revision({
          runs_listed: [
            listed(),
            listed({
              namespace: "platform",
              run_id: "r-2",
              grade: "",
              grade_source: "",
              graded_at: "",
              reported: null,
            }),
          ],
          reports: { open: 1, closed: 1, ids: ["rep-1", "rep-2"] },
          resolved_reports: ["rep-3"],
        }),
      ]),
    );
    show();
    fireEvent.click(await screen.findByRole("button", { name: V2 }));
    const runs = within(screen.getByRole("list", { name: "Runs" })).getAllByRole("listitem");
    expect(within(runs[0]).getByRole("link", { name: "r-1" })).toHaveAttribute("href", "/runs?namespace=team&run=r-1");
    expect(runs[0].textContent).toMatch(/^r-1completedpass by ci.+42sReported$/);
    expect(within(runs[1]).getByRole("link", { name: "r-2" })).toHaveAttribute(
      "href",
      "/runs?namespace=platform&run=r-2",
    );
    // A run stored elsewhere names where; it holds no report of the key.
    expect(runs[1].textContent).toBe("r-2platformcompletedUngraded42sUnknown");
    expect(screen.getByText("Problem reports: 1 open, 1 closed")).toBeVisible();
    const named = within(screen.getByRole("list", { name: "Problem reports" })).getAllByRole("link");
    expect(named.map((a) => a.textContent)).toEqual(["rep-1", "rep-2"]);
    expect(named[0]).toHaveAttribute("href", "/admin/review_queue?namespace=team&tab=reports&report=rep-1");
    expect(screen.getByText("Resolved by this revision:")).toBeVisible();
    const resolved = within(screen.getByRole("list", { name: "Resolved by this revision" })).getAllByRole("link");
    expect(resolved.map((a) => a.textContent)).toEqual(["rep-3"]);
  });

  // Fails when a person who does not administer the namespace sees a line about reports.
  it("hides report counts when the server sent null", async () => {
    getRevisionRuns.mockResolvedValue(answer([revision({ runs_listed: [listed()] })]));
    const { container } = show();
    fireEvent.click(await screen.findByRole("button", { name: V2 }));
    expect(screen.getByRole("list", { name: "Runs" })).toBeVisible();
    expect(container.textContent).not.toMatch(/problem report|resolved by/i);
  });

  // Fails when a revision whose runs are all stored elsewhere unfolds to nothing, or
  // the line lacks the link to what that means.
  it("says where the runs are when none is readable", async () => {
    getRevisionRuns.mockResolvedValue(answer([revision({ runs: 3, runs_readable: 0, runs_elsewhere: 3 })]));
    show();
    fireEvent.click(await screen.findByRole("button", { name: V2 }));
    expect(screen.getByText(/^The runs of this revision are stored where this read did not look\./)).toBeVisible();
    const link = screen.getByRole("link", { name: /^Runs stored where the call did not read/ });
    expect(link.getAttribute("href")).toMatch(/\/features\/runs#runs-stored-where-the-call-did-not-read$/);
    expect(screen.queryByRole("list", { name: "Runs" })).toBeNull();
  });

  // Fails when a skill's table shows a column the read record does not fill for a skill,
  // or the sentence that tells its counts from the fetch counts is missing.
  it("shows runs and grades only for a skill, with the sentence on fetch counts", async () => {
    const SKILL = "Revision 2. The record holds 5 reads of it by 2 readers. 3 runs read it.";
    getRevisionRuns.mockResolvedValue(
      answer(
        [
          revision({
            versions: ["2"],
            written_at: null,
            runs: 3,
            reported: null,
            retrieved_only: null,
            reliance_unknown: null,
            statement: SKILL,
            flags: [{ code: "repeated_failures", title: "2 or more runs were graded fail" }],
          }),
        ],
        { kind: "skill", key: "deploy-notes" },
      ),
    );
    show({ kind: "skill", itemKey: "deploy-notes" });
    expect(await rowTexts()).toEqual([
      "VersionsRunsGrades",
      "23Pass 3Fail 1Ungraded 2",
      `${SKILL}2 or more runs were graded fail`,
    ]);
    expect(
      screen.getByText(
        "The fetch counts above come from the skill's own fetch record; this table comes from the read record, so the two can differ.",
      ),
    ).toBeVisible();
  });

  // Fails when the read names more namespaces than the server takes, names the item's
  // own, or does not say how many it left out.
  it("sends at most a hundred run namespaces and says how many it left out", async () => {
    signIn(others(112));
    getRevisionRuns.mockResolvedValue(answer([revision()]));
    show();
    await table();
    expect(sent(0).runNamespaces).toHaveLength(100);
    expect(sent(0).runNamespaces).not.toContain("team");
    expect(sent(0).runNamespaces[0]).toBe("ns-000");
    expect(screen.getByText("Runs stored in 12 more namespaces you can read were not looked for.")).toBeVisible();
  });

  // Fails when the second read still names a namespace, or the line with the count and
  // the server's words is missing.
  it("reads without run namespaces after a refusal and says so", async () => {
    signIn(others(37));
    const DENIED = "the caller may not read namespace ns-003";
    getRevisionRuns.mockRejectedValueOnce(refusal(403, DENIED)).mockResolvedValue(answer([revision()]));
    show();
    await table();
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
    expect(sent(0).runNamespaces).toHaveLength(37);
    expect(sent(1).runNamespaces).toEqual([]);
    expect(sent(1).since).toBe(sent(0).since);
    expect(screen.getByText(`Runs stored in 37 other namespaces were not read: ${DENIED}`)).toBeVisible();
    cleanup();

    // The run rows of the namespaces named are more than one request reads.
    vi.clearAllMocks();
    const CEILING =
      "the query needs more rows, time or memory than this deployment allows one request; narrow it (fewer run namespaces or a shorter window)";
    getRevisionRuns.mockRejectedValueOnce(refusal(422, CEILING)).mockResolvedValue(answer([revision()]));
    show();
    await table();
    expect(sent(1).runNamespaces).toEqual([]);
    expect(screen.getByText(`Runs stored in 37 other namespaces were not read: ${CEILING}`)).toBeVisible();
    cleanup();

    // A refusal of the second read is shown as any refusal: no third read.
    vi.clearAllMocks();
    getRevisionRuns.mockRejectedValue(refusal(403, DENIED));
    show();
    expect((await screen.findByRole("alert")).textContent).toMatch(/^Couldn't load served revisions: /);
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
  });

  // Fails when the control is gone after the refusal, or choosing 7 days does not read again.
  it("keeps the window control after a too-wide read", async () => {
    const CEILING =
      "the query needs more rows, time or memory than this deployment allows one request; narrow it (a shorter window)";
    getRevisionRuns.mockRejectedValueOnce(refusal(422, CEILING)).mockResolvedValue(answer([revision()]));
    show();
    expect((await screen.findByRole("alert")).textContent).toBe(CEILING);
    // The same read answers the same: the window is what there is to change.
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    fireEvent.click(within(screen.getByRole("group", { name: "Window" })).getByRole("button", { name: "7 days" }));
    await table();
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
    expect(Date.now() - Date.parse(sent(1).since)).toBeGreaterThanOrEqual(7 * DAY_MS);
    expect(Date.now() - Date.parse(sent(1).since)).toBeLessThan(7 * DAY_MS + 60_000);
    expect(screen.getByRole("group", { name: "Window" })).toBeVisible();
  });

  // Fails when a cut list reads as the whole of it: the oldest versions left out, more
  // revisions than rows, or the server's sentence on the reports it did not read.
  it("says when the list was cut", async () => {
    const REPORTS = "Only the newest 500 problem reports on this item were read.";
    getRevisionRuns.mockResolvedValue(
      answer([revision(), revision({ versions: [V1] })], {
        truncated: true,
        revisions_total: 14,
        reports_truncated: true,
        statement: `The record holds reads of 14 revisions of this memory. ${REPORTS}`,
      }),
    );
    show();
    await table();
    expect(
      screen.getByText(
        "The oldest served versions in this window were cut from this read. Choose a shorter window to see every revision in it.",
      ),
    ).toBeVisible();
    expect(screen.getByText("Showing the 2 most recently served of 14 revisions.")).toBeVisible();
    expect(screen.getByText(new RegExp(`${REPORTS}$`))).toBeVisible();
  });

  // Fails when an empty record draws a table, or the line names another window than the one chosen.
  it("says no served read was recorded in the chosen window", async () => {
    getRevisionRuns.mockResolvedValue(answer([], { found: false, statement: "" }));
    show({ note: "Harm labels are counted against the key, not a version, and are not in this table." });
    expect(await screen.findByText("No served read recorded in the last 30 days.")).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText(STANDING)).toBeVisible();
    expect(
      screen.getByText("Harm labels are counted against the key, not a version, and are not in this table."),
    ).toBeVisible();
    fireEvent.click(within(screen.getByRole("group", { name: "Window" })).getByRole("button", { name: "90 days" }));
    expect(await screen.findByText("No served read recorded in the last 90 days.")).toBeVisible();
  });

  // Fails when a server a release behind leaves a heading, a line or an error where the
  // section would be, or the folded section reads before it is opened.
  it("shows no section for a server that does not know the op", async () => {
    getRevisionRuns.mockRejectedValue(refusal(404, "Not Found"));
    const { container } = render(<ServedRevisionsSection namespace="team" kind="document" itemKey="docs://runbook" />);
    const fold = screen.getByRole("button", { name: "Served revisions" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(getRevisionRuns).not.toHaveBeenCalled();
    fireEvent.click(fold);
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    cleanup();

    // The body alone tells its mount, which draws its own heading.
    const onAbsent = vi.fn();
    const body = show({ onAbsent });
    await waitFor(() => expect(onAbsent).toHaveBeenCalledTimes(1));
    expect(body.container).toBeEmptyDOMElement();
  });

  // Fails when the wait has no words, a failed read reads as an empty record, or Try
  // again does not read once more.
  it("shows the loading and the error state", async () => {
    let fail: (e: unknown) => void = () => {};
    getRevisionRuns.mockReturnValueOnce(
      new Promise((_, reject) => {
        fail = reject;
      }),
    );
    show();
    expect(await screen.findByText("Loading served revisions")).toBeVisible();
    // Nothing to narrow before the first answer.
    expect(screen.queryByRole("group", { name: "Window" })).toBeNull();
    fail(refusal(500, "the store did not answer"));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/^Couldn't load served revisions: .*the store did not answer/);
    expect(screen.queryByText(/No served read recorded/)).toBeNull();
    getRevisionRuns.mockResolvedValue(answer([revision()]));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await table();
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
  });

  // Fails when a person the server would refuse makes the read, or sees no reason.
  it("prints why the read is not made in place of it", async () => {
    useStore.setState({ myNamespaces: [] });
    resetNamespaceRoleCache();
    show();
    expect(await screen.findByText(/^Needs viewer on team/)).toBeVisible();
    expect(getRevisionRuns).not.toHaveBeenCalled();
  });
});
