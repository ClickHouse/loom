import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";

// A memory whose linked code changed says so above Linked code, with Still true beside it.
// A decision that offers Confirm has that clear the mark instead, and one whose reviews
// went unread offers neither.

const CHANGED: MemoryDetail = {
  found: true,
  memory_id: "m-1",
  value: "refresh_token retries twice",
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
  code: [
    {
      code_namespace: "code-a",
      path: "src/auth.py",
      symbol: "refresh_token",
      state: "changed",
      changed_since: "9b5c03f1d2e4",
    },
  ],
};
const VERIFIED = {
  verification: "human" as const,
  verified_by: "human:bob@example.com",
  verified_at: "2026-12-05T10:00:00Z",
};
const CLEARED: MemoryDetail = {
  ...CHANGED,
  ...VERIFIED,
  verified_at: "2026-12-10T08:00:00Z",
  code: CHANGED.code?.map((l) => ({ ...l, confirmed: true })),
};
const DECISION: MemoryDetail = {
  ...CHANGED,
  memory_type: "decision",
  origin: "recorded",
  review_actions: ["confirm"],
  review_refusals: {},
  review_refusal_text: {},
};
const EVENT = { ref: "#4127", kind: "pr", state: "merged", at: "2026-12-09T15:00:00Z", marks: true } as const;
const LINE = "Code changed: refresh_token in src/auth.py, commit 9b5c03f.";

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
  getNamespace: vi.fn(),
  verifyMemory: vi.fn(),
  memoryBacklinks: vi.fn(async () => ({ links_in: [], links_out: [] })),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
import * as api from "../api";
import { confirmAction } from "./ConfirmDialog";
import { toast, toastError } from "./Toast";

const bob: WhoAmI = {
  authenticated: true,
  subject: "bob@example.com",
  org: "dev",
  roles: ["USER"],
  is_service_account: false,
};
const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
const onChanged = vi.fn();

/** Opens the drawer on `detail` and answers its code mark, or null when it draws none. */
async function open(detail: MemoryDetail, role: MyNamespaceEntry["role"] = "writer") {
  vi.mocked(api.getMemory).mockResolvedValue(detail);
  useStore.setState({ authed: true, whoami: bob, myNamespaces: [grant(role)], identity });
  render(<MemoryInspector identity={identity} memoryKey="auth/retry" onClose={() => {}} onChanged={onChanged} />);
  await screen.findByText("Linked code");
  return screen.queryByRole("region", { name: "Code mark" });
}
const stillTrue = (mark: HTMLElement) => within(mark).queryByRole("button", { name: "Still true" });

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  sessionStorage.clear();
  vi.mocked(api.verifyMemory).mockResolvedValue({
    found: true,
    changed: true,
    ...VERIFIED,
    verified_at: "2026-12-10T08:00:00Z",
    content_sha256: "abc",
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("MemoryInspector code mark", () => {
  it("clears the mark of a verified memory with Still true, and Linked code keeps the state", async () => {
    const mark = (await open({ ...CHANGED, ...VERIFIED })) as HTMLElement;
    expect(mark).toHaveTextContent(LINE);
    expect(await axeViolations(mark)).toEqual([]);
    vi.mocked(api.getMemory).mockResolvedValue(CLEARED);
    await userEvent.click(stillTrue(mark) as HTMLElement);
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(
      "This signs the memory as checked by you against the code as it is now.",
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Marked still true; the code mark is cleared.", "ok"));
    expect(vi.mocked(api.verifyMemory).mock.calls[0][2]).toEqual({ revoke: false, ifMatchSha256: "abc" });
    await waitFor(() => expect(screen.queryByRole("region", { name: "Code mark" })).toBeNull());
    expect(screen.getByText("Code changed since 9b5c03f")).toBeInTheDocument();
    expect(screen.getByText("Still true, confirmed")).toBeInTheDocument();
    // The list is read again, so the card's badge goes too.
    expect(onChanged).toHaveBeenCalled();
  });

  // Fails when the recheck section draws a second Still true, or the one press leaves either
  // mark unsaid.
  it("settles a passed recheck time too, with the one Still true beside the code line", async () => {
    const mark = (await open({
      ...CHANGED,
      ...VERIFIED,
      recheck_at: "2026-12-09 15:00:00",
      recheck_due: true,
    })) as HTMLElement;
    const due = screen.getByRole("region", { name: "Due for a recheck" });
    expect(screen.getAllByRole("button", { name: "Still true" })).toHaveLength(1);
    expect(within(due).queryByRole("button", { name: "Still true" })).toBeNull();
    expect(within(due).getByRole("button", { name: "Edit" })).toBeInTheDocument();
    vi.mocked(api.getMemory).mockResolvedValue({ ...CLEARED, recheck_at: null, recheck_due: false });
    await userEvent.click(stillTrue(mark) as HTMLElement);
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(
      "This signs the memory as checked by you against the code as it is now.",
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Marked still true; the code mark is cleared, and it is no longer due for a recheck.",
        "ok",
      ),
    );
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
  });

  it("shows the mark gone after Verify too", async () => {
    await open(CHANGED);
    vi.mocked(api.getMemory).mockResolvedValue(CLEARED);
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Verify" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Code mark" })).toBeNull());
  });

  it("shows the verification when the read after Verify fails", async () => {
    await open(CHANGED);
    vi.mocked(api.getMemory).mockRejectedValue(new Error("down"));
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Verify" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(await screen.findByRole("menuitem", { name: "Remove verification" })).toBeInTheDocument();
  });

  it("says what the linked code relies on, with Still true, when only that changed", async () => {
    const mark = await open({
      ...CHANGED,
      code: CHANGED.code?.map((l) => ({ ...l, state: "fresh" as const, changed_since: "" })),
      dependencies_note:
        "Code it relies on changed: `rate` in `rules.py`, commit 1111111. Read it before you rely on this note.",
    });
    expect(mark).toHaveTextContent(
      "Code it relies on changed: rate in rules.py, commit 1111111. Read it before you rely on this note.",
    );
    expect(stillTrue(mark as HTMLElement)).toBeInTheDocument();
  });

  it("offers one Still true beside an out-of-date event, for both marks", async () => {
    const mark = await open({ ...CHANGED, events: [EVENT] });
    expect(mark).toHaveTextContent(LINE);
    await userEvent.click(screen.getByRole("button", { name: "Still true" }));
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(
      "This signs the memory as checked by you after the event and against the code as it is now.",
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Marked still true; the out-of-date label and the code mark are cleared.",
        "ok",
      ),
    );
  });

  it("leaves a decision's mark to Confirm, and stands alone while its reviews are unread", async () => {
    let mark = (await open(DECISION)) as HTMLElement;
    expect(stillTrue(mark)).toBeNull();
    expect(mark).toHaveTextContent("Confirm also clears this.");
    cleanup();

    mark = (await open({ ...DECISION, review_actions: ["withdraw"] })) as HTMLElement;
    expect(stillTrue(mark)).toBeInTheDocument();
    expect(mark).not.toHaveTextContent("Confirm");
    cleanup();

    // A read whose reviews went unread offers no action.
    const unread = { review_actions: [], degraded: ["decision_trust: review_records_unread"] };
    mark = (await open({ ...DECISION, ...unread })) as HTMLElement;
    expect(mark).toHaveTextContent(LINE);
    expect(stillTrue(mark)).toBeNull();
    expect(mark).not.toHaveTextContent("Confirm");
  });

  it("shows a viewer Still true unavailable with the role it needs", async () => {
    const button = stillTrue((await open(CHANGED, "viewer")) as HTMLElement);
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
  });

  describe("when all the linked code is gone", () => {
    const LEFT_OUT = "Search and recall leave out a memory when all its linked code is gone.";
    const GONE: MemoryDetail = {
      ...CHANGED,
      code: CHANGED.code?.map((l) => ({ ...l, state: "missing" as const })),
    };
    const policy = (code_change_policy?: string) =>
      vi.mocked(api.getNamespace).mockResolvedValue({ namespace: "team", code_change_policy } as api.NamespaceInfo);

    // Fails when the drawer does not say why search cannot find the memory, or how to bring it back.
    it("says that search leaves the memory out, and that Still true brings it back", async () => {
      policy();
      const mark = (await open(GONE)) as HTMLElement;
      expect(await within(mark).findByText(`${LEFT_OUT} Still true brings it back.`)).toBeInTheDocument();
      expect(vi.mocked(api.getNamespace).mock.calls[0][0]).toEqual({ org: "dev", namespace: "team" });
      expect(await axeViolations(mark)).toEqual([]);
      cleanup();

      // The one Still true stands beside the event, on the same drawer.
      const beside = (await open({ ...GONE, events: [EVENT] })) as HTMLElement;
      expect(await within(beside).findByText(`${LEFT_OUT} Still true brings it back.`)).toBeInTheDocument();
      cleanup();

      // A decision that offers Confirm has no Still true.
      const decision = (await open({ ...DECISION, code: GONE.code })) as HTMLElement;
      expect(await within(decision).findByText(LEFT_OUT)).toBeInTheDocument();
    });

    it("shows the mark alone while the policy loads, when it cannot be read and under flag", async () => {
      vi.mocked(api.getNamespace).mockReturnValue(new Promise(() => {}));
      expect(await open(GONE)).not.toHaveTextContent(LEFT_OUT);
      cleanup();

      for (const answer of [
        () => vi.mocked(api.getNamespace).mockRejectedValue(new Error("refused")),
        () => policy("flag"),
      ]) {
        answer();
        const mark = (await open(GONE)) as HTMLElement;
        await act(async () => {});
        expect(mark).toHaveTextContent("Code removed: refresh_token in src/auth.py");
        expect(mark).not.toHaveTextContent(LEFT_OUT);
        cleanup();
      }
    });

    it("reads no policy for a memory that the server serves", async () => {
      policy();
      const mark = await open({ ...GONE, pinned: true });
      await act(async () => {});
      expect(mark).not.toHaveTextContent(LEFT_OUT);
      expect(api.getNamespace).not.toHaveBeenCalled();
    });
  });

  it("draws no mark for current or moved code", async () => {
    expect(await open({ ...CHANGED, code: CHANGED.code?.map((l) => ({ ...l, state: "moved" as const })) })).toBeNull();
  });
});
