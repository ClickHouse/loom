import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, NamespaceInfo, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { MEMORY_CHANGED, memoryTargets, ProposeToNamespaceDialog } from "./ProposeToNamespaceDialog";

// A memory is proposed to another memory namespace the person writes, where it waits for an
// administrator of that namespace and is not served until accepted.

vi.mock("../components/Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getNamespace: vi.fn(async () => ({ classification: "standard" })),
    getMemory: vi.fn(),
    getMemoryById: vi.fn(),
    proposeMemoryTo: vi.fn(async () => ({ version: 1, status: "proposed" })),
  };
});
import { getMemory, getMemoryById, getNamespace, proposeMemoryTo, type MemoryById } from "../api";
import { toast, toastWithId } from "../components/Toast";

const entry = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});
const MINE = [
  entry("team"),
  entry("ops"),
  entry("design", { role: "admin" }),
  entry("docs", { role: "viewer" }),
  entry("waiting", { status: "pending" }),
  entry("col-r", { kind: "collection", title: "Research" }),
  entry("code-x", { kind: "code" }),
  entry("issues", { kind: "tracker" }),
];
const person: WhoAmI = { authenticated: true, subject: "o@example.com", org: "dev", roles: ["USER"], namespaces: [] };
const source = { org: "dev", namespace: "team", agent: "loom-ui" };
const ROW: MemoryDetail = {
  found: true,
  value: "deploys freeze on Fridays",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  tags: ["infra"],
};

function open(onClose = vi.fn()) {
  render(<ProposeToNamespaceDialog onClose={onClose} source={source} memoryKey="deploy/freeze" row={ROW} />);
  return onClose;
}

async function pick(namespace: string) {
  await userEvent.click(screen.getByLabelText(/Destination namespace/));
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(within(options).getByText(new RegExp(`^${namespace} ·`)));
}

beforeEach(() => {
  vi.clearAllMocks();
  // The read at the submit answers the row the drawer shows, unless a case says otherwise.
  vi.mocked(getMemory).mockResolvedValue(ROW);
  useStore.setState({ authed: true, whoami: person, myNamespaces: MINE, identity: source, view: "memories" });
});
afterEach(() => {
  cleanup();
  useStore.setState({
    whoami: null,
    myNamespaces: null,
    identity: null,
    inspectedMemoryKey: null,
    inspectedScope: null,
    inspectedAgent: "",
    inspectedOwner: null,
  });
});

describe("memoryTargets", () => {
  // A claim-only row the token names: list_mine answered no role on it, or did not read
  // the token's roles, and then the flat claim stands.
  it("offers no namespace the server answered the token holds no role on", () => {
    const token: WhoAmI = { ...person, roles: ["WRITER"], namespaces: ["team", "ops", "gated"] };
    const rows = [entry("team"), entry("ops"), entry("gated", { role: "jwt" })];
    expect(memoryTargets(Object.assign([...rows], { token_roles_read: true }), token, "team")).toEqual([
      { namespace: "ops", role: "writer" },
    ]);
    expect(memoryTargets(Object.assign([...rows], { token_roles_read: false }), token, "team")).toEqual([
      { namespace: "ops", role: "writer" },
      { namespace: "gated", role: "writer" },
    ]);
  });
});

describe("ProposeToNamespaceDialog", () => {
  // Fails when a namespace the person cannot write, a request to join, a repository, a
  // collection, a tracker or the memory's own namespace is offered.
  it("offers the other memory namespaces the person writes, with the role there", async () => {
    open();
    await userEvent.click(screen.getByLabelText(/Destination namespace/));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await within(options).findByText("ops · writer");
    expect([...options.querySelectorAll("[cui-select-item]")].map((o) => o.textContent)).toEqual([
      "ops · writer",
      "design · admin",
    ]);
  });

  it("says when the person writes no other memory namespace", async () => {
    useStore.setState({ myNamespaces: [entry("team"), entry("docs", { role: "viewer" })] });
    open();
    expect(await screen.findByText("No other namespace you can write to")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Propose memory" })).toBeDisabled();
  });

  // Fails when the dialog says nothing of the review, or sends before a namespace is picked.
  it("says who accepts the proposal and that it is served to no agent there before", async () => {
    open();
    const dialog = screen.getByRole("dialog", { name: "Propose to namespace" });
    expect(dialog).toHaveTextContent(
      "An admin decides in its Review queue. Teammates can read it during review. Agents recall it only after approval.",
    );
    expect(screen.getByRole("button", { name: "Propose memory" })).toBeDisabled();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails when the dialog leaves out that a proposal of a memory whose expiry removes its
  // text carries that expiry, or says it of a memory whose expiry does anything else.
  it("says the proposal's text goes with its source's when the source's expiry removes its text", () => {
    const said = "The copy's text is removed when this memory's expiry passes.";
    const shown = (row: MemoryDetail) => {
      const view = render(
        <ProposeToNamespaceDialog onClose={vi.fn()} source={source} memoryKey="deploy/freeze" row={row} />,
      );
      const text = screen.getByRole("dialog", { name: "Propose to namespace" }).textContent ?? "";
      view.unmount();
      return text;
    };
    const expiring = { ...ROW, expires_at: "2099-01-01T00:00:00Z" };
    expect(shown({ ...expiring, on_expire: "anonymize" })).toContain(`The original stays here. ${said}`);
    for (const row of [ROW, expiring, { ...expiring, on_expire: "tombstone" }, { ...ROW, on_expire: "anonymize" }]) {
      expect(shown(row)).not.toContain(said);
    }
  });

  it("proposes the memory and says it waits, with a way to that namespace's proposals", async () => {
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(proposeMemoryTo).toHaveBeenCalledWith("dev", "team", "ops", "deploy/freeze", ROW));
    expect(getMemory).toHaveBeenCalledWith(source, "deploy/freeze");
    expect(onClose).toHaveBeenCalled();
    const [said, kind, opts] = vi.mocked(toast).mock.calls[0];
    expect([said, kind, opts?.action?.label]).toEqual([
      "Proposal sent to ops. An admin must accept it before it appears in team recall.",
      "ok",
      "Open proposals",
    ]);
    opts?.action?.run();
    expect(useStore.getState().identity?.namespace).toBe("ops");
    expect(useStore.getState().view).toBe("admin:review_queue");
    const address = new URLSearchParams(location.search);
    expect([address.get("namespace"), address.get("tab"), address.get("key")]).toEqual([
      "ops",
      "proposals",
      "deploy/freeze",
    ]);
  });

  // Fails when the dialog proposes the row its drawer read earlier without reading the
  // memory again: a write since is another version, a scrub in place keeps the version
  // and changes the value, and a memory past its expiry reads as gone.
  it.each<[string, MemoryDetail]>([
    ["written since the drawer read it", { ...ROW, version: 4 }],
    ["saved again under another id", { ...ROW, memory_id: "m9" }],
    ["scrubbed under the same version", { ...ROW, value: "[REDACTED]" }],
    ["that reads as gone", { found: false } as MemoryDetail],
  ])("proposes nothing of a memory %s", async (_case, now) => {
    vi.mocked(getMemory).mockResolvedValueOnce(now);
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    expect(await screen.findByText(MEMORY_CHANGED)).toBeInTheDocument();
    expect(proposeMemoryTo).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when the proposal is built from the drawer's earlier read: the row the server
  // serves now holds the expiry the proposal carries.
  it("proposes the row it read again, not the drawer's", async () => {
    const now = { ...ROW, expires_at: "2099-01-01T00:00:00Z", on_expire: "anonymize" };
    vi.mocked(getMemory).mockResolvedValueOnce(now);
    open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(proposeMemoryTo).toHaveBeenCalledWith("dev", "team", "ops", "deploy/freeze", now));
  });

  // Fails when a read that did not answer lets the drawer's earlier row through.
  it("proposes nothing when the memory cannot be read again", async () => {
    vi.mocked(getMemory).mockRejectedValueOnce(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE" }));
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(getMemory).toHaveBeenCalled());
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(proposeMemoryTo).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when a proposal states the name of a restricted namespace, or of one whose
  // classification could not be read, to the readers of the destination.
  it.each<[string, () => Promise<NamespaceInfo | null>]>([
    ["restricted", async () => ({ classification: "restricted" }) as NamespaceInfo],
    ["unregistered", async () => null],
    ["unread", async () => Promise.reject(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE" }))],
  ])("names no source namespace that is %s", async (_case, answer) => {
    vi.mocked(getNamespace).mockImplementationOnce(answer);
    open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(proposeMemoryTo).toHaveBeenCalledWith("dev", null, "ops", "deploy/freeze", ROW));
  });

  it("opens a restatement in the destination under its real key and writer", async () => {
    vi.mocked(proposeMemoryTo).mockResolvedValueOnce({
      version: 1,
      status: "",
      conflict_verdict: "merge",
      memory_id: "m3",
    });
    vi.mocked(getMemoryById).mockResolvedValueOnce({
      found: true,
      namespace: "ops",
      agent: "other",
      memory_key: "deploy/constraint/freeze",
      memory_id: "m3",
      user_id: "-",
      session_id: "-",
    } as MemoryById);
    open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    const [said, , opts] = vi.mocked(toast).mock.calls[0];
    expect(said).toMatch(/ops already has.*No new copy or proposal/);
    await opts?.action?.run();
    const state = useStore.getState();
    expect(state.inspectedMemoryKey).toBe("deploy/constraint/freeze");
    expect(state.inspectedScope).toEqual({ namespace: "ops", exact: true, memoryId: "m3" });
  });

  it("never opens a namesake if the original is gone", async () => {
    vi.mocked(proposeMemoryTo).mockResolvedValueOnce({
      version: 1,
      status: "",
      conflict_verdict: "merge",
      memory_id: "m3",
    });
    vi.mocked(getMemoryById).mockResolvedValueOnce({ found: false } as MemoryById);
    open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await vi.mocked(toast).mock.calls[0][2]?.action?.run();
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
    expect(toast).toHaveBeenLastCalledWith(expect.stringContaining("no longer available"), "info");
  });

  it("says a proposal committed while only the lists lag, with the same way to it", async () => {
    vi.mocked(proposeMemoryTo).mockRejectedValueOnce(new ApiError({ status: 503, code: "PUBLICATION_PENDING" }));
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [said, kind, , opts] = vi.mocked(toastWithId).mock.calls[0];
    expect([said, kind, opts?.action?.label]).toEqual([
      "Proposal sent to ops. An admin must accept it before it appears in team recall.",
      "info",
      "Open proposals",
    ]);
  });

  // Fails when a refusal shows the server's field names, or closes the dialog.
  it.each([
    [
      new ApiError({ status: 409, code: "KEY_HOLDS_FACT", message: "already holds an accepted fact" }),
      "ops already has an accepted memory under deploy/freeze. Ask a namespace admin to review a correction. Use a different key for a separate fact.",
    ],
    [
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "if_match_sha256 does not match" }),
      "deploy/freeze is already in use in ops. Check Proposals for a pending decision or use a different key for a separate memory.",
    ],
    [
      new ApiError({
        status: 409,
        code: "PINNED_CONFLICT",
        message: "memory.set: 'deploy/freeze' is pinned; Change it with memory.update (keeps the pin)",
        detail: { code: "PINNED_CONFLICT", pinned_blocker_id: "m1", memory_key: "deploy/freeze" },
      }),
      "This proposal conflicts with a pinned memory in ops. Ask a namespace admin to review the pinned memory before proposing a change.",
    ],
    [
      new ApiError({
        status: 423,
        code: "LOCKED",
        message: "memory.set refused: memory 'deploy/freeze' is locked read_only (audit) by ana@acme.com",
        detail: { code: "LOCKED", lock_mode: "read_only", locked_by: "ana@acme.com" },
      }),
      "deploy/freeze is locked in ops by ana@acme.com, and a proposal cannot change it. An administrator of ops can unlock it before you propose again.",
    ],
    [
      new ApiError({
        status: 423,
        code: "LOCKED",
        message: "memory.set refused: memory 'deploy/freeze' is locked read_only (no reason recorded)",
        detail: { code: "LOCKED", lock_mode: "read_only", locked_by: "" },
      }),
      "deploy/freeze is locked in ops, and a proposal cannot change it. An administrator of ops can unlock it before you propose again.",
    ],
  ])("words a refusal of the key in the dialog (%s)", async (refusal, line) => {
    vi.mocked(proposeMemoryTo).mockRejectedValueOnce(refusal);
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(line);
    expect(onClose).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });
});
