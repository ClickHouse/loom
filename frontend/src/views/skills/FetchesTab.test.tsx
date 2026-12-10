import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, skillUsage, type SkillUsageResponse } from "../../api";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { FetchesTab } from "./FetchesTab";

// The Fetches tab: the server's sentences for one skill's counts, a row for each revision
// that was fetched, and who fetched it for an administrator of the namespace alone.

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  skillUsage: vi.fn(),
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
