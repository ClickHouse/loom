import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import { toast } from "../../components/Toast";
import type { MemoryProposal } from "../../api";
import { useStore } from "../../lib/state";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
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
  value_preview: "Deploys run on Tuesdays",
  sensitivity: "",
  created_at: "2000-01-01 00:00:00",
  graded_passes: 4,
  graded_fails: 0,
  ready: "accept",
};

function signIn(role: "viewer" | "writer" | "admin") {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "acme", roles: [role], is_service_account: false },
    myNamespaces: [{ namespace: "team", role, status: "active" } as never],
  });
}

beforeEach(() => {
  resetNamespaceRoleCache();
  signIn("admin");
  vi.mocked(api.getMemoryById).mockResolvedValue({
    found: true,
    memory_id: P.memory_id,
    memory_key: P.memory_key,
    namespace: "team",
    agent: P.agent,
    user_id: "proposal-user",
    session_id: "proposal-session",
    value: null,
    version: 1,
    pinned: false,
    created_at: null,
  });
  vi.mocked(api.memoryHistory).mockResolvedValue({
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
      },
    ],
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

/** Renders the panel over `rows` (of `total`), as its read on open answers them. */
async function show(rows: MemoryProposal[], total = rows.length) {
  vi.mocked(api.listProposals).mockResolvedValueOnce({ proposals: rows, total });
  render(<ProposalsPanel />);
  await screen.findAllByText(rows[0].memory_key);
}

describe("ProposalsPanel", () => {
  it.each([{ found: false }, { memory_id: "other" }, { namespace: "other" }, { memory_key: "other" }, { agent: "" }])(
    "refuses review when the id lookup cannot identify the proposal: %j",
    async (changed) => {
      const head = await api.getMemoryById("acme", P.memory_id);
      vi.mocked(api.getMemoryById).mockResolvedValueOnce({ ...head, ...changed });
      await show([P]);
      await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("This proposal is no longer available");
      expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeDisabled();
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
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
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
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
    expect(await screen.findByText("The complete proposal text")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeEnabled();
    expect(api.memoryHistory).toHaveBeenCalledWith(
      { org: "acme", namespace: "team", agent: P.agent, user_id: "proposal-user", session_id: "proposal-session" },
      P.memory_key,
      1,
      P.memory_id,
    );
  });

  it("reads the proposals when it opens, and accepts one", async () => {
    await show([P]);
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    expect(screen.getByText("Deploys run on Tuesdays")).toBeInTheDocument();
    expect(screen.getByText("ready to accept")).toBeInTheDocument();
    expect(api.listProposals).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
    expect(api.decideProposals).not.toHaveBeenCalled();
    await screen.findByText("The complete proposal text");
    expect(api.memoryHistory).toHaveBeenCalledWith(
      { org: "acme", namespace: "team", agent: P.agent, user_id: "proposal-user", session_id: "proposal-session" },
      P.memory_key,
      1,
      P.memory_id,
    );
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() =>
      expect(api.decideProposals).toHaveBeenCalledWith(
        { org: "acme", namespace: "team" },
        ["deploy_window"],
        "accept",
        { deploy_window: P.content_sha256 },
      ),
    );
    expect(await screen.findByText("No proposals")).toBeInTheDocument();
  });

  it("a service administrator can reject but cannot accept", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "agent", roles: ["admin"], is_service_account: true },
    });
    await show([P]);
    const accept = screen.getByRole("button", { name: "Accept deploy_window" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(accept);
    expect(api.memoryHistory).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Actions for deploy_window" }));
    expect(await screen.findByRole("menuitem", { name: "Reject" })).not.toHaveAttribute("aria-disabled", "true");
  });

  it("accepts only the hash returned with the complete displayed value", async () => {
    const currentHash = "b".repeat(64);
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({
      rows: [
        {
          memory_id: P.memory_id,
          content_sha256: currentHash,
          value: { keep: 1, second: null },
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
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
    await screen.findByText(/"second": null/);
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() =>
      expect(api.decideProposals).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, [P.memory_key], "accept", {
        [P.memory_key]: currentHash,
      }),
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
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This proposal is no longer available");
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeDisabled();
    expect(api.decideProposals).not.toHaveBeenCalled();
  });

  it("refuses review when the proposal has no matching history", async () => {
    vi.mocked(api.memoryHistory).mockResolvedValueOnce({ rows: [] });
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This proposal is no longer available");
    expect(screen.getByRole("button", { name: "Accept reviewed fact" })).toBeDisabled();
    expect(api.decideProposals).not.toHaveBeenCalled();
  });

  it("shows a viewer the proposals, and Accept and Reject unavailable with the role they need", async () => {
    signIn("viewer");
    await show([P]);
    expect(screen.getByText("Deploys run on Tuesdays")).toBeInTheDocument();
    const needs = "Needs admin on team. An admin of it can grant that.";
    const accept = screen.getByRole("button", { name: "Accept deploy_window" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription(needs);
    await userEvent.click(accept);
    await userEvent.click(screen.getByRole("button", { name: "Actions for deploy_window" }));
    const reject = await screen.findByRole("menuitem", { name: "Reject" });
    expect(reject).toHaveAccessibleDescription(needs);
    await userEvent.click(reject);
    expect(api.decideProposals).not.toHaveBeenCalled();
  });

  it("says a decision did not happen, and reads the list again", async () => {
    vi.mocked(api.decideProposals).mockResolvedValueOnce({
      decided: 0,
      results: [{ memory_key: "deploy_window", decided: false, status: "active", reason: "already accepted" }],
    });
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: "Actions for deploy_window" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Reject" }));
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
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    const before = useStore.getState().reviewDecisions;
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: "Actions for deploy_window" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Reject" }));
    await waitFor(() => expect(useStore.getState().reviewDecisions).toBe(before + 1));
  });

  it("offers no decision on a key two agents proposed, shows a high one as sensitive, and says the list is cut", async () => {
    const other = { ...P, memory_id: "m2", agent: "cursor", value_preview: "", sensitivity: "high" as const };
    const lone = { ...P, memory_id: "m3", memory_key: "standup_time" };
    await show([P, other, lone], 140);
    expect(screen.getAllByText("deploy_window")).toHaveLength(2);
    // A decision names only the key, so neither of the two can take one; each says why.
    for (const accept of screen.getAllByRole("button", { name: "Accept deploy_window" })) {
      expect(accept).toHaveAttribute("aria-disabled", "true");
      expect(accept).toHaveAccessibleDescription(/More than one proposal holds this key/);
    }
    expect(screen.queryByRole("button", { name: "Actions for deploy_window" })).toBeNull();
    expect(screen.getByRole("button", { name: "Accept standup_time" })).toBeInTheDocument();
    expect(screen.getByText("sensitive")).toBeInTheDocument();
    expect(screen.getByText("The newest 3 proposals are listed; decide some to see the rest.")).toBeInTheDocument();
  });

  it("says an accepted fact that contradicts another waits in Conflicts", async () => {
    vi.mocked(api.decideProposals).mockResolvedValueOnce({
      decided: 1,
      results: [{ memory_key: "deploy_window", decided: true, status: "conflicted", reason: "" }],
    });
    vi.mocked(api.listProposals).mockResolvedValue({ proposals: [], total: 0 });
    await show([P]);
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
    expect(api.decideProposals).not.toHaveBeenCalled();
    await screen.findByText("The complete proposal text");
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Accepted; it contradicts another fact, so it waits in Conflicts", "ok"),
    );
  });

  it("holds every row until the list is read again after a decision", async () => {
    let answer: (v: { proposals: MemoryProposal[]; total: number }) => void = () => {};
    const lone = { ...P, memory_id: "m3", memory_key: "standup_time" };
    await show([P, lone]);
    vi.mocked(api.listProposals).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    await userEvent.click(screen.getByRole("button", { name: "Accept deploy_window" }));
    expect(api.decideProposals).not.toHaveBeenCalled();
    await screen.findByText("The complete proposal text");
    await userEvent.click(screen.getByRole("button", { name: "Accept reviewed fact" }));
    await waitFor(() => expect(api.listProposals).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: "Accept standup_time" })).toBeDisabled();
    answer({ proposals: [lone], total: 1 });
    await waitFor(() => expect(screen.getByRole("button", { name: "Accept standup_time" })).toBeEnabled());
  });
});
