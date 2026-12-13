import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, getRevisionRuns, skillUsage, type SkillUsageResponse } from "../../api";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { FetchesTab } from "./FetchesTab";
// Loaded with the file: the tab imports the section when it draws, and a test's time
// bound is not for that first load.
import "../../flows/ServedRevisions";

// The Fetches tab: the server's sentences for one skill's counts, a row for each revision
// that was fetched, and who fetched it for an administrator of the namespace alone.

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  skillUsage: vi.fn(),
  getRevisionRuns: vi.fn(),
}));

const REPORT =
  "Counts cover the last 30 days and are lower bounds: the request ledger can drop a row, so each number reads as at least that many.";
const SKILL = "Revision 2 was fetched by at least 3 sessions of at least 2 principals in the last 30 days.";

/** What the page's read answered: one revision fetched, and one that only inspectors read. */
const ANSWER: SkillUsageResponse = {
  window_days: 30,
  statement: REPORT,
  skills: [
    {
      namespace: "ns",
      name: "deploy-notes",
      published_revision: 2,
      published_at: "2026-01-02 10:00:00",
      fetches: [
        {
          revision: 2,
          content_sha256: "a".repeat(64),
          sessions: 3,
          subjects: 2,
          last_at: "2026-01-05 10:00:00.000",
          inspector_fetches: 4,
        },
        { revision: 1, content_sha256: "b".repeat(64), sessions: 0, subjects: 0, last_at: null, inspector_fetches: 1 },
      ],
      stale: [],
      statement: SKILL,
    },
  ],
};

/** The same skill as the read that names who fetched answers it. */
const WITH_SUBJECTS: SkillUsageResponse = {
  ...ANSWER,
  skills: [
    {
      ...ANSWER.skills[0],
      subjects: [
        {
          subject: "sa:deploy-bot",
          revision: 2,
          transport: "mcp",
          consumer: "agent-host",
          first_at: "2026-01-03 10:00:00.000",
          last_at: "2026-01-05 10:00:00.000",
        },
        {
          subject: "alice",
          revision: 2,
          transport: "http",
          consumer: "loom-cli",
          first_at: "2026-01-04 10:00:00.000",
          last_at: "2026-01-04 11:00:00.000",
        },
      ],
    },
  ],
};

const usage = { answer: ANSWER, error: null };

/** Signs in `alice` with one role on `ns`. */
function signIn(role: "admin" | "viewer") {
  useStore.setState({
    authed: true,
    identity: { org: "dev", namespace: "other", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "dev", roles: [role], namespaces: ["ns"] },
    myNamespaces: [
      {
        namespace: "ns",
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
        kind: "memory",
      },
    ],
  });
  resetNamespaceRoleCache();
}

describe("The Fetches tab", () => {
  beforeEach(() => {
    vi.mocked(skillUsage).mockResolvedValue(WITH_SUBJECTS);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if the tab writes a sentence of its own for the counts, drops the server's
  // statement of what they cannot see, or words a fetch as an install or a use.
  it("says fetched, never installed", async () => {
    signIn("viewer");
    const { container } = render(<FetchesTab namespace="ns" name="deploy-notes" usage={usage} onRetry={() => {}} />);
    expect(screen.getByText(SKILL)).toBeVisible();
    expect(screen.getByText(REPORT)).toBeVisible();
    const table = screen.getByRole("table", { name: "Fetches of each revision" });
    const rows = within(table).getAllByRole("row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "RevisionSessionsPrincipalsLast fetchedLooks",
      expect.stringMatching(/^2at least 3at least 2.+4$/),
      "1at least 0at least 0—1",
    ]);
    expect(container.textContent).toMatch(/fetch/i);
    expect(container.textContent).not.toMatch(/install|in use|active|adopt/i);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the read that names who fetched is made for a caller the server refuses it
  // to, or if an administrator's tab does not make it or draws its rows in other words.
  it("shows who fetched only to an administrator", async () => {
    signIn("viewer");
    render(<FetchesTab namespace="ns" name="deploy-notes" usage={usage} onRetry={() => {}} />);
    expect(screen.getByText(SKILL)).toBeVisible();
    expect(screen.queryByRole("heading", { name: "Who fetched" })).toBeNull();
    expect(vi.mocked(skillUsage)).not.toHaveBeenCalled();
    cleanup();

    signIn("admin");
    render(<FetchesTab namespace="ns" name="deploy-notes" usage={usage} onRetry={() => {}} />);
    const who = await screen.findByRole("list", { name: "Who fetched" });
    const lines = within(who)
      .getAllByRole("listitem")
      .map((li) => li.textContent ?? "");
    expect(lines[0]).toMatch(/^sa:deploy-botfetched revision 2 between.+and.+, over MCP, as agent-host$/);
    expect(lines[1]).toMatch(
      /^alicefetched revision 2 between.+, over HTTP \(the command, an SDK or a job\), as loom-cli$/,
    );
    // One read, in the skill's namespace, that asks who fetched this skill.
    expect(vi.mocked(skillUsage)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(skillUsage).mock.calls[0][0]).toEqual({ org: "dev", namespace: "ns" });
    expect(vi.mocked(skillUsage).mock.calls[0][1]).toMatchObject({ name: "deploy-notes", bySubject: true });
  });

  // Fails if the tab reads the runs before the section is opened, reads them for another
  // skill, namespace or kind, or draws a column the read record does not fill for a skill.
  it("shows runs and grades under the fetch counts", async () => {
    signIn("viewer");
    const STATEMENT = "The record holds reads of 1 revision of this skill.";
    vi.mocked(getRevisionRuns).mockResolvedValue({
      found: true,
      kind: "skill",
      key: "deploy-notes",
      since: "2026-11-10T00:00:00Z",
      until: "2026-12-10T00:00:00Z",
      revisions: [
        {
          versions: ["2"],
          written_at: null,
          comparable: true,
          revision_recorded: true,
          first_served_at: "2026-12-04T09:00:00.000Z",
          last_served_at: "2026-12-05T10:00:00.000Z",
          receipts: 5,
          unlabelled_receipts: 0,
          runs: 3,
          runs_readable: 3,
          grades: { pass: 2, fail: 1, ungraded: 0 },
          runs_elsewhere: 0,
          runs_ambiguous: 0,
          flags: [],
          runs_listed: [],
          session_runs: 0,
          readers: 2,
          statement: "Revision 2. 3 runs read it.",
        },
      ],
      revisions_total: 1,
      truncated: false,
      statement: STATEMENT,
    });
    render(<FetchesTab namespace="ns" name="deploy-notes" usage={usage} onRetry={() => {}} />);
    const fold = await screen.findByRole("button", { name: "Served revisions" });
    // Under the counts: the fetch table stands before the section's heading.
    const fetches = screen.getByRole("table", { name: "Fetches of each revision" });
    expect(fetches.compareDocumentPosition(fold) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(vi.mocked(getRevisionRuns)).not.toHaveBeenCalled();
    fireEvent.click(fold);
    expect(await screen.findByText(STATEMENT)).toBeVisible();
    const rows = within(screen.getByRole("table", { name: "Served revisions" })).getAllByRole("row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "VersionsRunsGrades",
      "23Pass 2Fail 1Ungraded 0",
      "Revision 2. 3 runs read it.",
    ]);
    expect(vi.mocked(getRevisionRuns)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getRevisionRuns).mock.calls[0][0]).toEqual({ org: "dev", namespace: "ns" });
    expect(vi.mocked(getRevisionRuns).mock.calls[0][1]).toMatchObject({ kind: "skill", key: "deploy-notes" });
  });

  // Fails if a server that does not serve the read draws an error with a Retry.
  it("says one line on a server without the read", async () => {
    signIn("admin");
    const absent = { answer: null, error: new ApiError({ status: 404, message: "no such op" }) };
    render(<FetchesTab namespace="ns" name="deploy-notes" usage={absent} onRetry={() => {}} />);
    expect(screen.getByText("Fetch counts are not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
    await waitFor(() => expect(vi.mocked(skillUsage)).not.toHaveBeenCalled());
  });
});
