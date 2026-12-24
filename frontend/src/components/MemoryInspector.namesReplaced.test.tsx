import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, WhoAmI } from "../api";
import type { NamesReplaced } from "../api/namesReplaced";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";

// A memory that names something a replaced or set-aside decision was about says so above the
// upstream changes, with the decision to open and one Still true for every mark on it. A
// decision that offers Confirm has that clear the line instead.

const mark = (over: Partial<NamesReplaced> = {}): NamesReplaced => ({
  name: "REDIS_URL",
  about: "Redis",
  change: "replaced",
  changed_at: "2026-12-12T14:05:00Z",
  namespace: "team",
  memory_key: "decisions/store",
  memory_id: "d-1",
  agent: "planner",
  user_id: "ana",
  session_id: "s-1",
  text: "",
  ...over,
});
const NAMING: MemoryDetail = {
  found: true,
  memory_id: "m-1",
  value: "Export REDIS_URL before the tests.",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-12-01T09:00:00Z",
  status: "active",
  agent: "claude-code",
  user_id: "-",
  session_id: "-",
  actor: "human:bob@example.com",
  content_sha256: "abc",
  names_replaced: [mark()],
};
const CLEARED: MemoryDetail = { ...NAMING, names_replaced: undefined };
const CODE: MemoryDetail["code"] = [
  { code_namespace: "code-a", path: "a.py", symbol: "connect", state: "changed", changed_since: "9b5c03f1d2e4" },
];
const DECISION: MemoryDetail = {
  ...NAMING,
  memory_type: "decision",
  origin: "recorded",
  review_actions: ["confirm"],
  review_refusals: {},
  review_refusal_text: {},
};
const LINE =
  "Names REDIS_URL. A decision about Redis was replaced on 12 Dec: decisions/store. Check this note before you rely on it.";

vi.mock("./Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true), ConfirmViewport: () => null }));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  verifyMemory: vi.fn(),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
import * as api from "../api";
import { confirmAction } from "./ConfirmDialog";
import { toast } from "./Toast";

const bob: WhoAmI = {
  authenticated: true,
  subject: "bob@example.com",
  org: "dev",
  roles: ["USER"],
  is_service_account: false,
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
const inspect = vi.fn();

/** Opens the drawer on `detail` and answers its section, or null when it draws none. */
async function open(detail: MemoryDetail) {
  vi.mocked(api.getMemory).mockResolvedValue(detail);
  const writer = {
    namespace: "team",
    role: "writer",
    status: "active",
    visibility: "private",
    description: "",
    joined_at: null,
    is_new: false,
  } as const;
  useStore.setState({ authed: true, whoami: bob, myNamespaces: [writer], identity, inspect });
  render(<MemoryInspector identity={identity} memoryKey="setup/tests" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText(detail.value as string);
  return screen.queryByRole("region", { name: "Names something from a replaced decision" });
}
const stillTrue = () => screen.getByRole("button", { name: "Still true" });

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  sessionStorage.clear();
  vi.mocked(api.verifyMemory).mockResolvedValue({
    found: true,
    changed: true,
    verification: "human",
    verified_by: "human:bob@example.com",
    verified_at: "2026-12-14T08:00:00Z",
    content_sha256: "abc",
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("MemoryInspector names something from a replaced decision", () => {
  it("clears the line with Still true, then moves the focus to the Status and reads the counts", async () => {
    const section = (await open(NAMING)) as HTMLElement;
    expect(section).toHaveTextContent(LINE);
    expect(await axeViolations(section)).toEqual([]);
    const decisions = useStore.getState().reviewDecisions;
    vi.mocked(api.getMemory).mockResolvedValue(CLEARED);
    await userEvent.click(within(section).getByRole("button", { name: "Still true" }));
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(
      "This signs the memory as checked by you after the decision it names something from was replaced or set aside.",
    );
    await waitFor(() => expect(section).not.toBeInTheDocument());
    expect(toast).toHaveBeenCalledWith("Marked still true; the note about a replaced decision is cleared.", "ok");
    expect(screen.getByText("Active", { selector: "dd" })).toHaveFocus();
    expect(useStore.getState().reviewDecisions).toBe(decisions + 1);
  });

  // Fails when the recheck section draws a second Still true, or the one press leaves either
  // mark unsaid once the read after it finds the memory no longer due.
  it("settles a passed recheck time too, with the one Still true beside the line", async () => {
    const section = (await open({ ...NAMING, recheck_at: "2026-12-09 15:00:00", recheck_due: true })) as HTMLElement;
    const due = screen.getByRole("region", { name: "Due for a recheck" });
    expect(screen.getAllByRole("button", { name: "Still true" })).toHaveLength(1);
    expect(within(due).queryByRole("button", { name: "Still true" })).toBeNull();
    vi.mocked(api.getMemory).mockResolvedValue({ ...CLEARED, recheck_at: null, recheck_due: false });
    await userEvent.click(within(section).getByRole("button", { name: "Still true" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Marked still true; the note about a replaced decision is cleared, and it is no longer due for a recheck.",
        "ok",
      ),
    );
  });

  it("moves the focus to the drawer when the memory is gone after Still true", async () => {
    await open(NAMING);
    vi.mocked(api.getMemory).mockResolvedValue({ ...NAMING, found: false });
    await userEvent.click(stillTrue());
    await screen.findByText("Memory not found. It may have been deleted.");
    await waitFor(() => expect(screen.getByRole("dialog")).toHaveFocus());
  });

  it("opens the decision by its whole identity, in the namespace that holds it", async () => {
    const section = (await open({
      ...NAMING,
      names_replaced: [mark({ namespace: "platform", change: "set_aside" }), mark({ memory_id: "d-2", name: "Redis" })],
      names_replaced_more: 2,
    })) as HTMLElement;
    expect(section).toHaveTextContent("A decision about Redis was set aside on 12 Dec: platform/decisions/store.");
    expect(section).toHaveTextContent("and 2 more; Still true clears them all");
    await userEvent.click(within(section).getByRole("button", { name: "platform/decisions/store" }));
    expect(inspect).toHaveBeenCalledWith("decisions/store", {
      agent: "planner",
      userId: "ana",
      sessionId: "s-1",
      namespace: "platform",
    });
  });

  it("offers one Still true for the code mark and this line, and says both", async () => {
    const section = await open({ ...NAMING, code: CODE });
    expect(section).toHaveTextContent(LINE);
    await userEvent.click(stillTrue());
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(
      "This signs the memory as checked by you against the code as it is now and after the decision it names something from was replaced or set aside.",
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Marked still true; the code mark and the note about a replaced decision are cleared.",
        "ok",
      ),
    );
  });

  it("leaves the line to Confirm where a decision offers it, and names no button where none is", async () => {
    const marked = { ...DECISION, names_replaced_more: 1 };
    let section = (await open(marked)) as HTMLElement;
    expect(section).toHaveTextContent("Confirm also clears this.");
    expect(section).toHaveTextContent("and 1 more; Confirm clears them all");
    expect(within(section).queryByRole("button", { name: "Still true" })).toBeNull();
    cleanup();

    const unread = { review_actions: [], degraded: ["decision_trust: review_records_unread"] };
    section = (await open({ ...marked, ...unread })) as HTMLElement;
    expect(section).toHaveTextContent(/and 1 more$/);
    expect(section).not.toHaveTextContent(/Confirm|Still true/);
  });

  it("says only that the check did not run when the read could not tell", async () => {
    expect(await open({ ...CLEARED, degraded: ["memory.get: names_replaced_unread (partial)"] })).toBeNull();
    expect(
      screen.getByText("Could not check whether this names something from a replaced decision."),
    ).toBeInTheDocument();
    cleanup();

    expect(await open(CLEARED)).toBeNull();
    expect(screen.queryByText(/Could not check whether/)).toBeNull();
  });
});
