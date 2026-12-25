import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { ApiError } from "../lib/errors";
import { MemoryInspector, resetMemoryWrites } from "./MemoryInspector";
import { toast } from "./Toast";

// "Apply everywhere" makes a memory kept for one session, branch or person apply everywhere,
// by its id and the hash the drawer read; the toast's Undo gives the scope back.

const SCOPED: MemoryDetail = {
  found: true,
  memory_id: "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
  value: "use port 8081 for now",
  memory_type: "semantic",
  confidence: 0.8,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: ["scope:branch", "branch:feat/x", "repo:0123456789"],
  fact_scope: "branch",
  fact_branch: "feat/x",
  content_sha256: "ab".repeat(32),
  status: "active",
  agent: "claude-code",
  recheck_due: false,
};
const APPLIED = {
  applied: true,
  reason: "" as const,
  memory_id: SCOPED.memory_id ?? "",
  memory_key: "port_now",
  scope_before: "branch",
  scope_after: "everywhere",
  content_sha256: "cd".repeat(32),
};

vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => SCOPED),
    applyEverywhere: vi.fn(async () => APPLIED),
    setMemory: vi.fn(async () => ({ version: 4, pinned: false })),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { applyEverywhere, getMemory, setMemory } from "../api";

const member: MyNamespaceEntry = {
  namespace: "team",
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
  namespaces: ["team"],
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };

async function open() {
  render(<MemoryInspector identity={identity} memoryKey="port_now" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText("use port 8081 for now");
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
}

describe("MemoryInspector apply everywhere", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    resetMemoryWrites();
    vi.mocked(getMemory).mockResolvedValue(SCOPED);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "port_now",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("applies the row it read by id and hash, and its toast's Undo restores the scope", async () => {
    await open();
    expect(screen.getByText("branch feat/x only")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("menuitem", { name: "Apply everywhere" }));
    await waitFor(() => expect(applyEverywhere).toHaveBeenCalledTimes(1));
    expect(vi.mocked(applyEverywhere).mock.calls[0]).toEqual([
      "dev",
      SCOPED.memory_id,
      { undo: false, ifMatchSha256: SCOPED.content_sha256 },
    ]);
    const [said, kind, opts] = vi.mocked(toast).mock.calls[0];
    expect([said, kind, opts?.action?.label]).toEqual(["Applies everywhere now.", "ok", "Undo"]);

    vi.mocked(applyEverywhere).mockResolvedValueOnce({ ...APPLIED, scope_before: "everywhere", scope_after: "branch" });
    opts?.action?.run();
    await waitFor(() => expect(applyEverywhere).toHaveBeenCalledTimes(2));
    expect(vi.mocked(applyEverywhere).mock.calls[1]).toEqual(["dev", SCOPED.memory_id, { undo: true }]);
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith("Back to branch feat/x only.", "ok"));
  });

  it("adds a tag to the tags Apply everywhere left, when the tag is added while it is out", async () => {
    // As the server does, Apply everywhere takes the scope tags off and keeps the text's hash.
    let stored: MemoryDetail = SCOPED;
    vi.mocked(getMemory).mockImplementation(async () => stored);
    vi.mocked(setMemory).mockImplementation(async (_id, _key, _value, opts) => {
      stored = { ...stored, tags: opts?.tags ?? [] };
      return { version: 5, pinned: false };
    });
    let land: () => void = () => {};
    vi.mocked(applyEverywhere).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          land = () => {
            stored = {
              ...stored,
              tags: ["branch:feat/x", "repo:0123456789"],
              fact_scope: "everywhere",
              fact_branch: "",
            };
            resolve(APPLIED);
          };
        }),
    );
    await open();
    await userEvent.click(await screen.findByRole("menuitem", { name: "Apply everywhere" }));
    await waitFor(() => expect(applyEverywhere).toHaveBeenCalledTimes(1));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await new Promise((r) => setTimeout(r, 20));
    land();
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0][3]?.tags).toEqual(["branch:feat/x", "repo:0123456789", "ops"]);
    await waitFor(() => expect(stored.tags).toEqual(["branch:feat/x", "repo:0123456789", "ops"]));
  });

  it("names no branch in the undo's toast for a branch row whose tag names none", async () => {
    // The server leaves `fact_branch` out when no `branch:` tag is in a line's form, and the
    // row's own tag is read only when `fact_scope` is absent (`scopeWords`).
    const unnamed = { tags: ["scope:branch", "branch:Feature/Retry", "repo:0123456789"], fact_branch: undefined };
    vi.mocked(getMemory).mockResolvedValue({ ...SCOPED, ...unnamed });
    await open();
    expect(screen.getByText("one branch only")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("menuitem", { name: "Apply everywhere" }));
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    const [, , opts] = vi.mocked(toast).mock.calls[0];

    vi.mocked(applyEverywhere).mockResolvedValueOnce({ ...APPLIED, scope_before: "everywhere", scope_after: "branch" });
    opts?.action?.run();
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith("Back to one branch only.", "ok"));
  });

  it("says who can read a person's memory on a button named for that", async () => {
    const mine = { fact_scope: "person" as const, fact_scope_label: "(applies to you)" };
    vi.mocked(getMemory).mockResolvedValue({ ...SCOPED, ...mine });
    render(<MemoryInspector identity={identity} memoryKey="port_now" onClose={() => {}} onChanged={() => {}} />);
    await userEvent.hover(await screen.findByRole("button", { name: "Who can read this memory" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Everyone in this namespace can read it.");
  });

  it("offers no apply for a memory that applies everywhere", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...SCOPED, tags: [], fact_scope: undefined, fact_branch: undefined });
    await open();
    await screen.findByRole("menuitem", { name: "Copy live to namespace…" });
    expect(screen.queryByRole("menuitem", { name: "Apply everywhere" })).toBeNull();
  });

  it.each([
    [new ApiError({ status: 409, code: "PRECONDITION_FAILED" }), "This memory changed since it was read; reload it."],
    [
      new ApiError({ status: 409, code: "PINNED_CONFLICT" }),
      "A pinned memory says otherwise. Edit or unpin it first, then apply everywhere.",
    ],
    [new ApiError({ status: 409, code: "EXPIRED" }), "This memory has expired; nothing was changed."],
    [
      new ApiError({ status: 409, code: "LOCKED", message: "the memory is locked" }),
      "Not changed: the memory is locked",
    ],
    [new ApiError({ status: 404 }), "Apply everywhere is not on this server yet; try again after the upgrade."],
  ])("says why a refused apply changed nothing (%s)", async (refusal, said) => {
    vi.mocked(applyEverywhere).mockRejectedValueOnce(refusal);
    await open();
    await userEvent.click(await screen.findByRole("menuitem", { name: "Apply everywhere" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "error"));
  });
});
