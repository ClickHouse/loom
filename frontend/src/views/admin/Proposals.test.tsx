import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import { toast, toastError } from "../../components/Toast";
import type { MemoryById, MemoryHistoryEntry, MemoryProposal } from "../../api";
import { useStore } from "../../lib/state";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { axeViolations } from "../../test/axe";
import { ProposalsPanel } from "./Proposals";

vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    getMemoryById: vi.fn(),
    memoryHistory: vi.fn(),
    listProposals: vi.fn(),
    decideProposals: vi.fn(async () => ({ decided: 1, results: [] })),
  };
});

const P: MemoryProposal = {
  content_sha256: "a".repeat(64),
  memory_key: "deploy_window",
  memory_id: "m1",
  agent: "claude-code",
  actor: "process:sa:release-bot",
  value_preview: "Deploys run on Tuesdays",
  sensitivity: "",
  created_at: "2000-01-01 00:00:00",
  graded_passes: 4,
  graded_fails: 0,
  ready: "accept",
};
/** A reason as the server words it. */
const READY = { code: "policy_ready", title: "Meets the evidence thresholds" };
const SCOPE = { org: "acme", namespace: "team" };
const HOME = "/admin/review_queue?tab=proposals";
const address = () => window.location.pathname + window.location.search;

function signIn(role: "viewer" | "writer" | "admin") {
  useStore.setState({
    identity: { ...SCOPE, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "acme", roles: [role], is_service_account: false },
    myNamespaces: [{ namespace: "team", role, status: "active" } as never],
  });
}

beforeEach(() => {
  window.history.replaceState(null, "", HOME);
  resetNamespaceRoleCache();
  signIn("admin");
  listed = [];
  vi.mocked(api.getMemoryById).mockImplementation(async (_org, id) =>
    whole(listed.find((p) => p.memory_id === id) ?? P),
  );
  vi.mocked(api.memoryHistory).mockImplementation(async (_id, _key, _limit, memoryId) => ({
    rows: [revision(listed.find((p) => p.memory_id === memoryId) ?? P)],
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
  vi.mocked(api.decideProposals).mockImplementation(async () => ({ decided: 1, results: [] }));
});

type Listed = Awaited<ReturnType<typeof api.listProposals>>;

/** The proposals the panel was shown, which the read by id answers from. */
let listed: MemoryProposal[] = [];

/** The identity and read precondition token of proposal `p`, as the read by id answers it. */
function whole(p: MemoryProposal, over: Partial<MemoryById> = {}): MemoryById {
  return {
    found: true,
    memory_id: p.memory_id,
    namespace: "team",
    memory_key: p.memory_key,
    agent: p.agent,
    user_id: "proposal-user",
    session_id: "proposal-session",
    content_sha256: "d".repeat(64),
    value: null,
    version: 1,
    pinned: false,
    created_at: null,
    ...over,
  };
}

/** The complete value and canonical approval hash of the selected historical revision. */
function revision(p: MemoryProposal, over: Partial<MemoryHistoryEntry> = {}): MemoryHistoryEntry {
  return {
    memory_id: p.memory_id,
    content_sha256: p.content_sha256,
    value: "The complete proposal text",
    version: 1,
    status: "proposed",
    tombstoned_at: null,
    redacted_at: null,
    source_trace: "",
    created_at: "2000-01-01 00:00:00",
    ...over,
  };
}

/** Renders the panel over `rows` (of `total`), as its read on open answers them. */
async function show(rows: MemoryProposal[], total = rows.length) {
  listed = rows;
  vi.mocked(api.listProposals).mockResolvedValueOnce({ proposals: rows, total });
  render(<ProposalsPanel />);
  await screen.findAllByText(rows[0].memory_key);
}

/** Renders the panel at an address that names `key`: the list read answers `rows`, the
 *  read by key answers `keyed`, or fails with it. */
function showLinked(key: string, rows: MemoryProposal[], keyed: Listed | Error) {
  listed = rows;
  window.history.replaceState(null, "", `${HOME}&key=${key}`);
  vi.mocked(api.listProposals).mockImplementation(async (_id, opts) => {
    if (!opts?.keys) return { proposals: rows, total: rows.length };
    if (keyed instanceof Error) throw keyed;
    return keyed;
  });
  render(<ProposalsPanel />);
}

/** Renders the panel at an address that names `key` over `rows`, with the read by key held.
 *  The function returned settles that read, with its answer or the error it fails with, and
 *  resolves once the panel has taken it. */
function showLinkedHeld(key: string, rows: MemoryProposal[]): (late: Listed | Error) => Promise<void> {
  let settle: (late: Listed | Error) => void = () => {};
  const keyed = new Promise<Listed>((resolve, reject) => {
    settle = (late) => (late instanceof Error ? reject(late) : resolve(late));
  });
  listed = rows;
  window.history.replaceState(null, "", `${HOME}&key=${key}`);
  vi.mocked(api.listProposals).mockImplementation((_id, opts) =>
    opts?.keys ? keyed : Promise.resolve({ proposals: rows, total: rows.length }),
  );
  render(<ProposalsPanel />);
  return (late) =>
    act(async () => {
      settle(late);
      // The panel's handlers are first in line on this promise.
      await keyed.catch(() => {});
    });
}

/** The notice that says `words`, by its live region. */
async function notice(words: string): Promise<HTMLElement> {
  const region = (await screen.findByText(words)).closest<HTMLElement>("[role='status']");
  if (!region) throw new Error(`"${words}" is not in a status region`);
  return region;
}

/** The value drawn beside `term` in the review's facts. */
function fact(dialog: HTMLElement, term: string): HTMLElement {
  return within(dialog).getByText(term, { selector: "dt" }).nextElementSibling as HTMLElement;
}

/** Opens the review of the row under `key` and waits for its complete text. */
async function open(key = P.memory_key, text = "The complete proposal text") {
  await userEvent.click(screen.getAllByRole("button", { name: key })[0]);
  const dialog = await screen.findByRole("dialog", { name: "Review proposal" });
  await within(dialog).findByText(text);
  return dialog;
}

describe("ProposalsPanel", () => {
  it.each([{ found: false }, { memory_id: "other" }, { namespace: "other" }, { memory_key: "other" }, { agent: "" }])(
    "refuses review when the id lookup cannot identify the proposal: %j",
    async (changed) => {
      vi.mocked(api.getMemoryById).mockResolvedValueOnce(whole(P, changed));
      await show([P]);
      await userEvent.click(screen.getByRole("button", { name: P.memory_key }));
      expect(await screen.findByRole("alert")).toHaveTextContent("This proposal is no longer available");
      expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
      expect(api.memoryHistory).not.toHaveBeenCalled();
    },
  );

  it("finds the proposal when a preceding server ignores the memory id filter", async () => {
    const target = {
      memory_id: P.memory_id,
      content_sha256: P.content_sha256,
      value: "The complete proposal text",
      version: 1,
      status: "proposed",
      tombstoned_at: null,
      redacted_at: null,
      source_trace: "",
      created_at: "2000-01-01 00:00:00",
    };
    const other = { ...target, memory_id: "other", version: 2, tombstoned_at: "2000-01-02 00:00:00" };
    vi.mocked(api.memoryHistory).mockImplementation(async (id, _key, limit) => ({
      rows: (id.agent === P.agent && id.user_id === "proposal-user" && id.session_id === "proposal-session"
        ? [target]
        : [...Array.from({ length: 501 }, () => other), target]
      ).slice(0, limit),
    }));
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: P.memory_key }));
    expect(await screen.findByText("The complete proposal text")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeEnabled();
    expect(api.getMemoryById).toHaveBeenCalledWith("acme", P.memory_id, { omit_high_value: true });
  });

  it("reads the selected proposal when another identity has a newer deleted revision", async () => {
    const target = {
      memory_id: P.memory_id,
      content_sha256: P.content_sha256,
      value: "The complete proposal text",
      version: 1,
      status: "proposed",
      tombstoned_at: null,
      redacted_at: null,
      source_trace: "",
      created_at: "2000-01-01 00:00:00",
    };
    const other = { ...target, memory_id: "other", version: 2, tombstoned_at: "2000-01-02 00:00:00" };
    vi.mocked(api.memoryHistory).mockImplementation(async (_id, _key, limit, memoryId) => ({
      rows: (memoryId === P.memory_id ? [target] : [other, target]).slice(0, limit),
    }));
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: P.memory_key }));
    expect(await screen.findByText("The complete proposal text")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeEnabled();
    expect(api.memoryHistory).toHaveBeenCalledWith(
      { org: "acme", namespace: "team", agent: P.agent, user_id: "proposal-user", session_id: "proposal-session" },
      P.memory_key,
      1,
      P.memory_id,
    );
  });

  it("scopes history to the unset user and session when the id lookup sends neither", async () => {
    vi.mocked(api.getMemoryById).mockResolvedValueOnce(whole(P, { user_id: "", session_id: undefined }));
    await show([P]);
    await open();
    expect(api.memoryHistory).toHaveBeenCalledWith(
      { ...SCOPE, agent: P.agent, user_id: "-", session_id: "-" },
      P.memory_key,
      1,
      P.memory_id,
    );
  });

  it("reads the proposals when it opens, and accepts one", async () => {
    await show([{ ...P, advice: "accept", advice_reasons: [READY] }]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    expect(screen.getByText("Deploys run on Tuesdays")).toBeInTheDocument();
    expect(screen.getByText("Ready to accept")).toBeInTheDocument();
    expect(api.listProposals).toHaveBeenCalledTimes(1);
    expect(api.getMemoryById).not.toHaveBeenCalled();
    await open();
    expect(api.decideProposals).not.toHaveBeenCalled();
    expect(api.memoryHistory).toHaveBeenCalledWith(
      { org: "acme", namespace: "team", agent: P.agent, user_id: "proposal-user", session_id: "proposal-session" },
      P.memory_key,
      1,
      P.memory_id,
    );
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() =>
      expect(api.decideProposals).toHaveBeenCalledWith(
        SCOPE,
        ["deploy_window"],
        "accept",
        { deploy_window: P.content_sha256 },
        "",
      ),
    );
    expect(await screen.findByText("No proposals")).toBeInTheDocument();
  });

  it("a service administrator can reject but cannot accept", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "agent", roles: ["admin"], is_service_account: true },
    });
    await show([P]);
    await open();
    const accept = screen.getByRole("button", { name: "Accept reviewed fact" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription("Acceptance needs an authenticated human administrator.");
    await userEvent.click(accept);
    expect(api.decideProposals).not.toHaveBeenCalled();
    const reject = screen.getByRole("button", { name: "Reject" });
    expect(reject).not.toHaveAttribute("aria-disabled");
    await userEvent.click(reject);
    await waitFor(() => expect(api.decideProposals).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.decideProposals).mock.calls[0][2]).toBe("reject");
  });

  it("accepts only the hash returned with the complete displayed value", async () => {
    const currentHash = "b".repeat(64);
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({
      rows: [
        {
          memory_id: P.memory_id,
          content_sha256: currentHash,
          value: { keep: 1, second: null, empty: {} },
          version: 2,
          status: "proposed",
          tombstoned_at: null,
          redacted_at: null,
          source_trace: "",
          created_at: "2000-01-01 00:00:00",
        },
      ],
    });
    vi.mocked(api.decideProposals).mockResolvedValueOnce({
      decided: 1,
      results: [{ memory_key: P.memory_key, decided: true, status: "active", reason: "" }],
    });
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: P.memory_key }));
    const text = await screen.findByText(/"second": null/);
    expect(text).toHaveTextContent('"empty": {}');
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() =>
      expect(api.decideProposals).toHaveBeenCalledWith(
        SCOPE,
        [P.memory_key],
        "accept",
        { [P.memory_key]: currentHash },
        "",
      ),
    );
  });

  it.each([
    { memory_id: "another-memory" },
    { status: "active" },
    { tombstoned_at: "2000-01-01 00:00:00" },
    { redacted_at: "2000-01-01 00:00:00" },
    { content_sha256: "" },
  ])("refuses an unavailable reviewed revision: %j", async (changed) => {
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({
      rows: [
        {
          memory_id: P.memory_id,
          content_sha256: P.content_sha256,
          value: "The complete proposal text",
          version: 1,
          status: "proposed",
          tombstoned_at: null,
          redacted_at: null,
          source_trace: "",
          created_at: "2000-01-01 00:00:00",
          ...changed,
        },
      ],
    });
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: P.memory_key }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This proposal is no longer available");
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    expect(api.decideProposals).not.toHaveBeenCalled();
  });

  it("refuses review when the proposal has no matching history", async () => {
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({ rows: [] });
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: P.memory_key }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This proposal is no longer available");
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    expect(api.decideProposals).not.toHaveBeenCalled();
  });

  it("a failed full-history read leaves both decisions unavailable", async () => {
    vi.mocked(api.memoryHistory).mockRejectedValueOnce(new Error("no history answer"));
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: P.memory_key }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not read the full proposal");
    for (const name of ["Reject", "Accept reviewed fact"]) {
      const decision = screen.getByRole("button", { name });
      expect(decision).toBeDisabled();
      await userEvent.click(decision);
    }
    expect(api.decideProposals).not.toHaveBeenCalled();
    expect(api.getMemoryById).toHaveBeenCalledTimes(1);
  });

  it("the key opens the review for a viewer, with both decisions unavailable and the role they need", async () => {
    signIn("viewer");
    await show([P]);
    expect(screen.getByText("Deploys run on Tuesdays")).toBeInTheDocument();
    await open();
    const needs = "Needs admin on team. An admin of it can grant that.";
    for (const name of ["Reject", "Accept reviewed fact"]) {
      const decision = screen.getByRole("button", { name });
      expect(decision).toHaveAttribute("aria-disabled", "true");
      expect(decision).toHaveAccessibleDescription(needs);
      await userEvent.click(decision);
    }
    expect(screen.getByRole("textbox", { name: "Reason for rejecting" })).toBeDisabled();
    expect(api.decideProposals).not.toHaveBeenCalled();
  });

  it("says a decision did not happen, and reads the list again", async () => {
    vi.mocked(api.decideProposals).mockResolvedValueOnce({
      decided: 0,
      results: [{ memory_key: "deploy_window", decided: false, status: "active", reason: "already accepted" }],
    });
    await show([P]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Not decided: already accepted", "info"));
    await waitFor(() => expect(api.listProposals).toHaveBeenCalledTimes(2));
  });

  // The sidebar reads its counts again for the namespace it shows, so a decision never
  // changes another namespace's count and an accept that waits in Conflicts stays counted.
  it("asks the sidebar to read its counts again once a decision lands", async () => {
    vi.mocked(api.decideProposals).mockResolvedValueOnce({
      decided: 1,
      results: [{ memory_key: "deploy_window", decided: true, status: "rejected", reason: "" }],
    });
    const before = useStore.getState().reviewDecisions;
    await show([P]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(useStore.getState().reviewDecisions).toBe(before + 1));
    expect(toast).toHaveBeenCalledWith("Rejected", "ok");
  });

  it("shows a high proposal as sensitive, and says the list is cut", async () => {
    const high = { ...P, memory_id: "m2", memory_key: "door_code", value_preview: "", sensitivity: "high" as const };
    await show([P, high], 140);
    expect(screen.getByText("sensitive")).toBeInTheDocument();
    expect(screen.getByText("The newest 2 proposals are listed; decide some to see the rest.")).toBeInTheDocument();
  });

  it("shows the advice badge and reason chips", async () => {
    // Titles no client could hold: the words on screen are the server's, also for a code
    // this build does not know.
    const advised: MemoryProposal = {
      ...P,
      advice: "accept",
      advice_reasons: [
        { code: "policy_ready", title: "Thresholds met, the server says" },
        { code: "from_a_later_server", title: "Words only the server knows" },
      ],
    };
    const blocked: MemoryProposal = {
      ...P,
      memory_id: "m2",
      memory_key: "standup_time",
      advice: "",
      advice_reasons: [READY, { code: "contradicts_fact", title: "A conflict is recorded" }],
    };
    const failing: MemoryProposal = {
      ...P,
      memory_id: "m3",
      memory_key: "rollback_rule",
      ready: "reject",
      advice: "reject",
      advice_reasons: [{ code: "policy_reject", title: "At the failed-run limit" }],
    };
    await show([advised, blocked, failing]);
    const cells = (key: string) =>
      within(screen.getByRole("button", { name: key }).closest("tr") as HTMLElement).getAllByRole("cell");
    // In the Fact cell, after the preview: the badge, then the reasons in the server's order.
    const cell = cells("deploy_window")[0];
    const inOrder = [
      "Deploys run on Tuesdays",
      "Ready to accept",
      "Thresholds met, the server says",
      "Words only the server knows",
    ].map((words) => within(cell).getByText(words));
    for (let i = 1; i < inOrder.length; i++)
      expect(inOrder[i - 1].compareDocumentPosition(inOrder[i]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The Graded runs cell holds the counts alone, and no client-side wording is left.
    expect(cells("deploy_window")[3]).toHaveTextContent(/4 passed · 0 failed$/);
    expect(screen.queryByText(/ready to (accept|reject)/)).toBeNull();
    expect(within(cell).queryByText(READY.title)).toBeNull();
    // A blocker empties the badge and stays on the row; a rejection is its own badge.
    expect(within(cells("standup_time")[0]).queryByText("Ready to accept")).toBeNull();
    expect(within(cells("standup_time")[0]).getByText(READY.title)).toBeInTheDocument();
    expect(within(cells("standup_time")[0]).getByText("A conflict is recorded")).toBeInTheDocument();
    expect(within(cells("rollback_rule")[0]).getByText("Suggest rejecting")).toBeInTheDocument();
    expect(within(cells("rollback_rule")[0]).getByText("At the failed-run limit")).toBeInTheDocument();

    // The review shows the same, after the graded runs and above the text.
    const dialog = await open();
    const advice = fact(dialog, "Advice");
    expect(advice).toHaveTextContent("Ready to accept");
    expect(advice).toHaveTextContent("Thresholds met, the server says");
    expect(advice).toHaveTextContent("Words only the server knows");
    const runs = fact(dialog, "Graded runs");
    expect(runs.compareDocumentPosition(advice) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const text = within(dialog).getByText("The complete proposal text");
    expect(advice.compareDocumentPosition(text) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("shows no advice for an answer without the fields", async () => {
    // A server a release behind: `ready` alone, which the tab does not turn into advice.
    await show([P]);
    expect(P.ready).toBe("accept");
    expect(screen.queryByText(/ready to accept/i)).toBeNull();
    const row = screen.getByRole("button", { name: P.memory_key }).closest("tr") as HTMLElement;
    expect(within(row).getAllByRole("cell")[3]).toHaveTextContent(/4 passed · 0 failed$/);
    const dialog = await open();
    expect(within(dialog).queryByText("Advice")).toBeNull();
    expect(within(dialog).queryByText(/ready to accept/i)).toBeNull();
  });

  it("says an accepted fact that contradicts another waits in Conflicts", async () => {
    vi.mocked(api.decideProposals).mockResolvedValueOnce({
      decided: 1,
      results: [{ memory_key: "deploy_window", decided: true, status: "conflicted", reason: "" }],
    });
    await show([P]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Accepted; it contradicts another fact, so it waits in Conflicts", "ok"),
    );
  });

  it("holds every row until the list is read again after a decision", async () => {
    let answer: (v: Listed) => void = () => {};
    const lone = { ...P, memory_id: "m3", memory_key: "standup_time" };
    await show([P, lone]);
    vi.mocked(api.listProposals).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() => expect(api.listProposals).toHaveBeenCalledTimes(2));
    const other = screen.getByRole("button", { name: "standup_time" });
    expect(other).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(other);
    expect(api.getMemoryById).toHaveBeenCalledTimes(1);
    await act(async () => answer({ proposals: [lone], total: 1 }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "standup_time" })).not.toHaveAttribute("aria-disabled"),
    );
  });

  it("a row names who proposed it, and the cell is empty for a server that sends none", async () => {
    const { actor: _none, ...unnamed } = { ...P, memory_id: "m2", memory_key: "standup_time" };
    await show([{ ...P, actor: "human:bob@example.com" }, unnamed]);
    expect(screen.getByRole("columnheader", { name: "Proposed by" })).toBeInTheDocument();
    const cells = (key: string) =>
      within(screen.getByRole("button", { name: key }).closest("tr") as HTMLElement).getAllByRole("cell");
    expect(cells("deploy_window")[2]).toHaveTextContent("bob@example.com");
    // The table repeats the column's name in each cell for a narrow screen; nothing follows it.
    expect(cells("standup_time")[2]).toHaveTextContent(/^Proposed by$/);
  });

  it("the dialog shows the proposer, the agent, when it was first proposed and its graded runs above the text", async () => {
    await show([{ ...P, graded_passes: 4, graded_fails: 1 }]);
    const dialog = await open();
    expect(fact(dialog, "Key")).toHaveTextContent(P.memory_key);
    expect(fact(dialog, "Proposed by")).toHaveTextContent("Release Bot bot");
    expect(fact(dialog, "Proposed by")).toHaveTextContent("an agent");
    expect(fact(dialog, "Agent")).toHaveTextContent("claude-code");
    expect(fact(dialog, "First proposed").querySelector("time")).toHaveAttribute(
      "dateTime",
      "2000-01-01T00:00:00.000Z",
    );
    expect(fact(dialog, "Graded runs")).toHaveTextContent("4 passed · 1 failed");
    expect(fact(dialog, "Graded runs")).toHaveTextContent("Graded runs relied on this key, not on this exact text.");
    const text = within(dialog).getByText("The complete proposal text");
    const facts = fact(dialog, "Graded runs").closest("dl") as HTMLElement;
    expect(facts.compareDocumentPosition(text) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("says no graded run has used the key when none has", async () => {
    await show([{ ...P, graded_passes: 0, graded_fails: 0, ready: "" }]);
    const dialog = await open();
    const runs = fact(dialog, "Graded runs");
    expect(runs).toHaveTextContent("No graded run has used this key.");
    expect(runs).not.toHaveTextContent("passed");
  });

  it("says so when the reader proposed it", async () => {
    await show([{ ...P, actor: "human:Alice" }]);
    const dialog = await open();
    const by = fact(dialog, "Proposed by");
    expect(by).toHaveTextContent("a person");
    expect(by).toHaveTextContent("You proposed this, so another administrator accepts it.");
    // A hint: the server's answer decides, so the decision stays available.
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).not.toHaveAttribute("aria-disabled");
  });

  it("shows no proposer for a server that sends none", async () => {
    const { actor: _none, ...unnamed } = P;
    await show([unnamed]);
    const dialog = await open();
    expect(within(dialog).queryByText("Proposed by")).toBeNull();
    expect(fact(dialog, "Agent")).toHaveTextContent("claude-code");
  });

  it("Reject sends the hash of the text shown and the reason", async () => {
    const shown = "c".repeat(64);
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({
      rows: [revision(P, { content_sha256: shown, version: 2 })],
    });
    await show([P]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await open();
    const reason = screen.getByRole("textbox", { name: "Reason for rejecting" });
    expect(reason).toHaveAccessibleDescription(
      "Optional. Kept on the rejected fact. A rejection cannot be undone: the fact has to be proposed again.",
    );
    expect(reason).toHaveAttribute("maxlength", "512");
    await userEvent.type(reason, "  Out of date ");
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() =>
      expect(api.decideProposals).toHaveBeenCalledWith(
        SCOPE,
        ["deploy_window"],
        "reject",
        { deploy_window: shown },
        "Out of date",
      ),
    );
  });

  it("Accept sends no reason", async () => {
    // The client drops the reason of an acceptance, so this case runs it and reads the request.
    const actual = await vi.importActual<typeof import("../../api")>("../../api");
    vi.mocked(api.decideProposals).mockImplementationOnce(actual.decideProposals);
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ decided: 1, results: [] }));
    vi.stubGlobal("fetch", fetchMock);
    await show([P]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await open();
    await userEvent.type(screen.getByRole("textbox", { name: "Reason for rejecting" }), "typed, then accepted");
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Accepted", "ok"));
    const sent = fetchMock.mock.calls.filter(([url]) => url.endsWith("/v1/memory.proposal_decide"));
    expect(sent).toHaveLength(1);
    const { consumer: _every, ...body } = JSON.parse(String(sent[0][1]?.body));
    expect(body).toEqual({
      ...SCOPE,
      memory_keys: ["deploy_window"],
      decision: "accept",
      approved_sha256: { deploy_window: P.content_sha256 },
    });
  });

  it("a decision that fails keeps the review open, with its text and the typed reason", async () => {
    vi.mocked(api.decideProposals).mockRejectedValueOnce(new Error("no answer"));
    await show([P]);
    const dialog = await open();
    await userEvent.type(screen.getByRole("textbox", { name: "Reason for rejecting" }), "Out of date");
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Decision failed", expect.any(Error)));
    // Nothing was decided: both decisions are offered again over the same review.
    await waitFor(() => expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled());
    expect(dialog).toBeInTheDocument();
    expect(within(dialog).getByText("The complete proposal text")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Reason for rejecting" })).toHaveValue("Out of date");
    expect(address()).toBe(`${HOME}&key=deploy_window`);
    // The list holds what it held, so it is not read again.
    expect(api.listProposals).toHaveBeenCalledTimes(1);
    // The second try sends the reason typed before the first.
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    await screen.findByText("No proposals");
    expect(api.decideProposals).toHaveBeenCalledTimes(2);
    expect(api.decideProposals).toHaveBeenLastCalledWith(
      SCOPE,
      ["deploy_window"],
      "reject",
      { deploy_window: P.content_sha256 },
      "Out of date",
    );
  });

  it("a key two proposals hold opens with neither decision available", async () => {
    const other = { ...P, memory_id: "m2", agent: "cursor" };
    const lone = { ...P, memory_id: "m3", memory_key: "standup_time" };
    await show([P, other, lone]);
    expect(screen.getAllByRole("button", { name: "deploy_window" })).toHaveLength(2);
    await open();
    // A decision names only the key, so neither of the two can take one; each says why.
    for (const name of ["Reject", "Accept reviewed fact"]) {
      const decision = screen.getByRole("button", { name });
      expect(decision).toHaveAttribute("aria-disabled", "true");
      expect(decision).toHaveAccessibleDescription(/More than one proposal holds this key/);
      await userEvent.click(decision);
    }
    expect(api.decideProposals).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await open("standup_time");
    expect(screen.getByRole("button", { name: "Reject" })).not.toHaveAttribute("aria-disabled");
  });

  it("opening a proposal writes its key to the address and closing drops it", async () => {
    await show([P]);
    const length = window.history.length;
    await open();
    expect(address()).toBe(`${HOME}&key=deploy_window`);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(address()).toBe(HOME);
    // Closing returns the focus to the row's key.
    await waitFor(() => expect(screen.getByRole("button", { name: "deploy_window" })).toHaveFocus());
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(address()).toBe(HOME);
    // A decision drops it too, and the focus goes to the panel: the decided row leaves.
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    await screen.findByText("No proposals");
    expect(address()).toBe(HOME);
    expect(screen.getByText("No proposals").closest("[tabindex='-1']")).toHaveFocus();
    expect(window.history.length).toBe(length);
  });

  it("the key in the address opens its dialog", async () => {
    showLinked("deploy_window", [P], { proposals: [P], total: 1 });
    const dialog = await screen.findByRole("dialog", { name: "Review proposal" });
    await within(dialog).findByText("The complete proposal text");
    // No row has to be on screen behind it, so the review names the key itself.
    expect(fact(dialog, "Key")).toHaveTextContent(P.memory_key);
    expect(api.listProposals).toHaveBeenCalledWith(SCOPE, expect.objectContaining({ keys: ["deploy_window"] }));
    // One read beside the list's.
    expect(api.listProposals).toHaveBeenCalledTimes(2);
    expect(api.getMemoryById).toHaveBeenCalledWith("acme", "m1", { omit_high_value: true });
    expect(address()).toBe(`${HOME}&key=deploy_window`);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(address()).toBe(HOME);
    // No row opened it: the focus goes to the panel.
    expect(screen.getByRole("table", { name: "Proposals" }).closest("[tabindex='-1']")).toHaveFocus();
  });

  it("a high proposal linked beyond the list uses the complete history value and approval hash", async () => {
    const high = {
      ...P,
      memory_id: "m2",
      memory_key: "door_code",
      sensitivity: "high" as const,
      value_preview: "",
      content_sha256: "",
    };
    const fullHash = "e".repeat(64);
    vi.mocked(api.getMemoryById).mockResolvedValueOnce(whole(high, { content_sha256: "", sensitivity: "high" }));
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({
      rows: [revision(high, { content_sha256: fullHash, value: { code: "1234", second: null, empty: {} } })],
    });
    showLinked(high.memory_key, [P], { proposals: [high], total: 1 });
    const dialog = await screen.findByRole("dialog", { name: "Review proposal" });
    const text = await within(dialog).findByText(/"second": null/);
    expect(text).toHaveTextContent('"empty": {}');
    expect(api.getMemoryById).toHaveBeenCalledWith("acme", high.memory_id, { omit_high_value: true });
    expect(api.memoryHistory).toHaveBeenCalledWith(
      { ...SCOPE, agent: high.agent, user_id: "proposal-user", session_id: "proposal-session" },
      high.memory_key,
      1,
      high.memory_id,
    );
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() =>
      expect(api.decideProposals).toHaveBeenCalledWith(
        SCOPE,
        [high.memory_key],
        "accept",
        { [high.memory_key]: fullHash },
        "",
      ),
    );
  });

  it("Back to an address that names a key opens it, and to one that names none closes it", async () => {
    await show([P]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [P], total: 1 });
    window.history.replaceState(null, "", `${HOME}&key=deploy_window`);
    act(() => void window.dispatchEvent(new PopStateEvent("popstate")));
    await screen.findByRole("dialog", { name: "Review proposal" });
    window.history.replaceState(null, "", HOME);
    act(() => void window.dispatchEvent(new PopStateEvent("popstate")));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("a key that is not pending shows the missing notice, and dismissing it drops the key", async () => {
    showLinked("gone_key", [P], { proposals: [], total: 0 });
    const missing = await notice("No pending proposal has this key.");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(address()).toBe(`${HOME}&key=gone_key`);
    await userEvent.click(within(missing).getByRole("button", { name: "close" }));
    expect(screen.queryByText("No pending proposal has this key.")).toBeNull();
    expect(address()).toBe(HOME);
    // The button pressed leaves with the notice: the focus goes to the panel.
    expect(screen.getByRole("table", { name: "Proposals" }).closest("[tabindex='-1']")).toHaveFocus();
  });

  it("a key several proposals hold says how many and opens no dialog", async () => {
    const other = { ...P, memory_id: "m2", agent: "cursor" };
    showLinked("deploy_window", [P, other], { proposals: [P, other], total: 2 });
    await notice("2 pending proposals hold this key, so this link opens none of them.");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.getMemoryById).not.toHaveBeenCalled();
  });

  it("a server that ignores the key filter still opens the right row", async () => {
    const asked = { ...P, memory_id: "m2", memory_key: "standup_time" };
    showLinked("standup_time", [P, asked], {
      proposals: [P, asked],
      total: 2,
      ignored_args: ["memory_keys"],
    });
    await screen.findByRole("dialog", { name: "Review proposal" });
    expect(api.getMemoryById).toHaveBeenCalledWith("acme", "m2", { omit_high_value: true });
  });

  it("a server that ignores the key filter says the proposal is not among the newest listed", async () => {
    showLinked("old_key", [P], { proposals: [P], total: 140, ignored_args: ["memory_keys"] });
    await notice("This proposal is not among the newest 1 listed.");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says a proposal could not be opened, and keeps the key for a reload", async () => {
    const failed = new Error("unreachable");
    showLinked("deploy_window", [P], failed);
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't open the proposal", failed, { read: true }));
    expect(address()).toBe(`${HOME}&key=deploy_window`);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // The address names key_a, and its read is still out when a click opens a row: another
  // key's, or key_a's own.
  describe.each(["key_b", "key_a"])("with the review of %s opened by a click", (opened) => {
    it.each<[string, Listed | Error]>([
      ["with a match", { proposals: [{ ...P, memory_id: "ma", memory_key: "key_a" }], total: 1 }],
      ["with no match", { proposals: [], total: 0 }],
      ["with a failure", new Error("unreachable")],
    ])("a read of the address's key that answers late %s leaves that review as it is", async (_how, late) => {
      const a = { ...P, memory_id: "ma", memory_key: "key_a" };
      const b = { ...P, memory_id: "mb", memory_key: "key_b" };
      const answer = showLinkedHeld("key_a", [a, b]);
      await screen.findAllByText("key_b");
      const dialog = await open(opened);
      await userEvent.type(screen.getByRole("textbox", { name: "Reason for rejecting" }), "Out of date");
      await answer(late);
      expect(screen.getByRole("dialog", { name: "Review proposal" })).toBe(dialog);
      expect(fact(dialog, "Key")).toHaveTextContent(opened);
      expect(within(dialog).getByText("The complete proposal text")).toBeInTheDocument();
      expect(screen.getByRole("textbox", { name: "Reason for rejecting" })).toHaveValue("Out of date");
      expect(address()).toBe(`${HOME}&key=${opened}`);
      expect(api.getMemoryById).toHaveBeenCalledTimes(1);
      expect(screen.queryByText("No pending proposal has this key.")).toBeNull();
      expect(toastError).not.toHaveBeenCalled();
    });
  });

  it("the table is one tab stop and Enter opens the current row", async () => {
    const second = { ...P, memory_id: "m2", memory_key: "standup_time" };
    await show([P, second]);
    const keys = ["deploy_window", "standup_time"].map((name) => screen.getByRole("button", { name }));
    await waitFor(() => expect(keys.map((k) => k.tabIndex)).toEqual([0, -1]));
    keys[0].focus();
    await userEvent.keyboard("{ArrowDown}");
    expect(keys[1]).toHaveFocus();
    expect(keys.map((k) => k.tabIndex)).toEqual([-1, 0]);
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({
      rows: [revision(second, { value: "Standup is at ten" })],
    });
    await userEvent.keyboard("{Enter}");
    const dialog = await screen.findByRole("dialog", { name: "Review proposal" });
    expect(await within(dialog).findByText("Standup is at ten")).toBeInTheDocument();
  });

  it("the open dialog has no accessibility violation", async () => {
    await show([P]);
    const dialog = await open();
    expect(await axeViolations(dialog)).toEqual([]);
  });
});
