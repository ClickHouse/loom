import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";

// A memory that names a PR or issue as unfinished after it merged or closed shows the
// event, and Still true, Edit and Delete beside it. Still true is a person's attestation:
// it never revokes, and it is offered only where the server takes it from this page.

const MERGED = { ref: "#4127", kind: "pr", state: "merged", at: "2026-12-09T15:00:00Z", cue: "waiting" } as const;
const MARKED: MemoryDetail = {
  found: true,
  memory_id: "m-1",
  value: "waiting on PR #4127 before the release",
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
  events: [{ ...MERGED, marks: true }],
};
const CLEARED: MemoryDetail = {
  ...MARKED,
  verification: "human",
  verified_by: "human:bob@example.com",
  verified_at: "2026-12-10T08:00:00Z",
  events: [{ ...MERGED, marks: false }],
};
const ATTESTED = {
  found: true,
  changed: true,
  verified_by: "human:bob@example.com",
  verified_at: "2026-12-10T08:00:00Z",
  verification: "human" as const,
  content_sha256: "abc",
};

vi.mock("./Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true), ConfirmViewport: () => null }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(),
    verifyMemory: vi.fn(),
    pinMemory: vi.fn(async () => ({ version: 4, pinned: true })),
    setMemory: vi.fn(async () => ({ version: 4, pinned: false })),
    deleteMemory: vi.fn(async () => ({ tombstoned: true, version: 4 })),
    isSingleUser: vi.fn(() => false),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import * as api from "../api";
import { confirmAction } from "./ConfirmDialog";
import { toast, toastError, toastWithId } from "./Toast";

const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const bob: WhoAmI = {
  authenticated: true,
  subject: "bob@example.com",
  org: "dev",
  roles: ["USER"],
  is_service_account: false,
};
// As /v1/whoami answers a call with no token: not authenticated, with the server's claims.
const signInOff: WhoAmI = { authenticated: false, subject: "you", org: "dev", roles: ["PLATFORM_ADMIN"] };
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
const row = { ...identity, agent: "claude-code", user_id: "-", session_id: "-" };
const W = "Needs writer on team. An admin of it can grant that.";
const NO_PERSON_HERE =
  "Sign-in is off on this deployment, so no one attests here as a person. Ask your coding agent to mark it still true.";
const SIGNS = "This signs the memory as checked by you after the event.";

async function openDrawer(detail: MemoryDetail, whoami: WhoAmI = bob, role: MyNamespaceEntry["role"] = "writer") {
  vi.mocked(api.getMemory).mockResolvedValue(detail);
  useStore.setState({ authed: true, whoami, myNamespaces: [grant(role)], identity });
  render(<MemoryInspector identity={identity} memoryKey="release/blocker" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText(detail.value as string);
}

/** Opens the drawer on `detail`; the function it answers moves the drawer to another key. */
async function openMovable(detail: MemoryDetail) {
  vi.mocked(api.getMemory).mockResolvedValue(detail);
  useStore.setState({ authed: true, whoami: bob, myNamespaces: [grant("writer")], identity });
  const drawer = (memoryKey: string) => (
    <MemoryInspector identity={identity} memoryKey={memoryKey} onClose={() => {}} onChanged={() => {}} />
  );
  const { rerender } = render(drawer("release/blocker"));
  await screen.findByText(detail.value as string);
  return (memoryKey: string) => rerender(drawer(memoryKey));
}

/** Opens the drawer on `detail` and answers its Events row. */
async function open(detail: MemoryDetail = MARKED, whoami: WhoAmI = bob, role: MyNamespaceEntry["role"] = "writer") {
  await openDrawer(detail, whoami, role);
  return screen.getByRole("region", { name: "Out of date" });
}

const stillTrue = (events: HTMLElement) => within(events).getByRole("button", { name: "Still true" });

/** Reads answer the row as the writes left it; `hold` keeps the next read out until the
 *  function it answers is called, and that read then answers the row as it was sent. */
function serve(start: MemoryDetail) {
  let stored = start;
  vi.mocked(api.getMemory).mockImplementation(async () => stored);
  vi.mocked(api.setMemory).mockImplementation(async (_id, _key, _value, opts) => {
    stored = { ...stored, tags: opts?.tags ?? [] };
    return { version: 4, pinned: false };
  });
  onTestFinished(() => {
    vi.mocked(api.setMemory).mockImplementation(async () => ({ version: 4, pinned: false }));
  });
  return {
    hold: () => {
      let answer: () => void = () => {};
      vi.mocked(api.getMemory).mockImplementationOnce(() => {
        const sent = stored;
        return new Promise<MemoryDetail>((resolve) => {
          answer = () => resolve(sent);
        });
      });
      return () => answer();
    },
    change: (fields: Partial<MemoryDetail>) => {
      stored = { ...stored, ...fields };
    },
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("MemoryInspector out-of-date events", () => {
  it("shows the event with Still true, Edit and Delete, and no row while nothing marks it", async () => {
    const events = await open();
    expect(within(events).getByText("Out of date: PR #4127 merged 2026-12-09, after this memory was written"));
    for (const name of ["Still true", "Edit", "Delete"])
      expect(within(events).getByRole("button", { name })).not.toHaveAttribute("aria-disabled");
    expect(await axeViolations(events)).toEqual([]);
    cleanup();

    await openDrawer(CLEARED);
    expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull();
  });

  it("names an attestation older than the event, so Verified by and Out of date both read true", async () => {
    const events = await open({
      ...MARKED,
      verification: "human",
      verified_by: "human:ana@example.com",
      verified_at: "2026-12-05T10:00:00Z",
    });
    expect(within(events).getByText("Verified by ana@example.com on 2026-12-05, before this event.")).toBeVisible();
  });

  it("attests a verified memory with revoke false and the shown hash, never revoking, then toasts and reads it again", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    const events = await open({
      ...MARKED,
      verification: "human",
      verified_by: "human:bob@example.com",
      verified_at: "2026-12-05T10:00:00Z",
    });
    vi.mocked(api.getMemory).mockResolvedValue(CLEARED);
    await userEvent.click(stillTrue(events));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Mark as still true, signed as you?",
      message: SIGNS,
      confirmLabel: "Still true",
    });
    await waitFor(() =>
      expect(api.verifyMemory).toHaveBeenCalledWith(row, "release/blocker", { revoke: false, ifMatchSha256: "abc" }),
    );
    expect(api.verifyMemory).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Marked still true; the out-of-date label is cleared.", "ok"),
    );
    // The memory is read again, and the mark it no longer carries goes with the row.
    await waitFor(() => expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull());
    expect(api.getMemory).toHaveBeenCalledTimes(2);
  });

  it("sends nothing when the confirm is cancelled", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const events = await open();
    await userEvent.click(stillTrue(events));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(api.verifyMemory).not.toHaveBeenCalled();
  });

  it("says a teammate's memory will count as verified by another person, and the signer's own will not", async () => {
    let events = await open({ ...MARKED, actor: "human:ana@example.com" });
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({
      title: "Mark as still true, signed as you?",
      message: `${SIGNS} Because ana@example.com wrote it, it will count as verified by another person.`,
    });
    cleanup();

    events = await open({ ...MARKED, actor: "" });
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[1][0].message).toBe(
      `${SIGNS} Because no writer is recorded on it, it will count as verified by another person.`,
    );
    cleanup();

    events = await open();
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[2][0].message).toBe(SIGNS);
  });

  it("is disabled with the reason when sign-in is off and no single user exists, and sends no verify", async () => {
    const events = await open(MARKED, signInOff);
    const button = stillTrue(events);
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(NO_PERSON_HERE);
    await userEvent.click(button);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(api.verifyMemory).not.toHaveBeenCalled();
  });

  it("is enabled on a single-user page, which attests as the one user", async () => {
    vi.mocked(api.isSingleUser).mockReturnValue(true);
    vi.mocked(api.verifyMemory).mockResolvedValue({ ...ATTESTED, verified_by: "human:you" });
    const events = await open({ ...MARKED, actor: "human:you" }, signInOff);
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(SIGNS);
    await waitFor(() =>
      expect(api.verifyMemory).toHaveBeenCalledWith(row, "release/blocker", { revoke: false, ifMatchSha256: "abc" }),
    );
  });

  it("is disabled for a service account", async () => {
    const events = await open(MARKED, { ...bob, subject: "sa:ci-bot", is_service_account: true });
    const button = stillTrue(events);
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(
      "Still true is a person's attestation, and this session is a service account.",
    );
    await userEvent.click(button);
    expect(api.verifyMemory).not.toHaveBeenCalled();
  });

  it("reads the memory again for a tag edit that drops the read after Still true", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    const events = await open({ ...MARKED, tags: ["release"] });
    const row = serve({ ...MARKED, tags: ["release"] });
    row.change(CLEARED);
    const answer = row.hold(); // the read after Still true
    await userEvent.click(stillTrue(events));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    // The read before ops's write, and the one the edit reads in place of the read it drops.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull());
    answer();
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByText("ops")).toBeVisible();
    expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull();
  });

  it("shows a viewer Still true, Edit and Delete unavailable with the role they need", async () => {
    const events = await open(MARKED, bob, "viewer");
    for (const name of ["Still true", "Edit", "Delete"]) {
      const button = within(events).getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(W);
      await userEvent.click(button);
    }
    expect(confirmAction).not.toHaveBeenCalled();
    expect(api.verifyMemory).not.toHaveBeenCalled();
    expect(api.deleteMemory).not.toHaveBeenCalled();
  });

  it("reads the memory again when the text changed since the drawer read it", async () => {
    const refused = new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { current_sha256: "def" } });
    vi.mocked(api.verifyMemory).mockRejectedValueOnce(refused);
    const events = await open();
    vi.mocked(api.getMemory).mockResolvedValue({ ...MARKED, value: "the release shipped", content_sha256: "def" });
    await userEvent.click(stillTrue(events));
    await waitFor(() =>
      expect(toastWithId).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
        refused,
      ),
    );
    expect(await screen.findByText("the release shipped")).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalledWith("Marked still true; the out-of-date label is cleared.", "ok");
  });
});

// A memory past the recheck time its writer set offers Still true and Edit. A verified
// memory there is confirmed with an attestation that never revokes: Verify would take the
// attestation away first.
const DUE: MemoryDetail = {
  ...MARKED,
  events: [],
  verification: "human",
  verified_by: "human:bob@example.com",
  verified_at: "2026-11-01T08:00:00Z",
  recheck_at: "2026-12-09 15:00:00",
  recheck_after_seconds: 604800,
  recheck_due: true,
};
// What Still true leaves on a due memory: its next recheck time.
const CONFIRMED = { recheck_at: "2026-12-17 08:00:00", recheck_due: false };

describe("MemoryInspector recheck due", () => {
  const due = () => screen.getByRole("region", { name: "Due for a recheck" });

  it("says when the time passed, offers Still true and Edit, and nothing while it is not due", async () => {
    await openDrawer(DUE);
    expect(
      within(due()).getByText(
        "Due for a recheck since 2026-12-09: check it at its source, then mark it still true or edit it.",
      ),
    ).toBeVisible();
    for (const name of ["Still true", "Edit"])
      expect(within(due()).getByRole("button", { name })).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull();
    expect(await axeViolations(due())).toEqual([]);
    cleanup();

    await openDrawer({ ...DUE, recheck_due: false });
    expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull();
  });

  it("confirms a verified memory with revoke false and the shown hash, then reads it again", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await openDrawer(DUE);
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, recheck_at: "2026-12-17 08:00:00", recheck_due: false });
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Mark as still true, signed as you?",
      message: "This signs the memory as checked by you now.",
      confirmLabel: "Still true",
    });
    await waitFor(() =>
      expect(api.verifyMemory).toHaveBeenCalledWith(row, "release/blocker", { revoke: false, ifMatchSha256: "abc" }),
    );
    expect(api.verifyMemory).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Marked still true; it is no longer due for a recheck.", "ok"),
    );
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
  });

  it("leaves the memory the drawer moved to when Still true answers after the move", async () => {
    const other: MemoryDetail = {
      ...DUE,
      memory_id: "m-2",
      value: "the deploy runbook lives in the wiki",
      recheck_due: false,
    };
    let attest: (r: typeof ATTESTED) => void = () => {};
    vi.mocked(api.verifyMemory).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          attest = resolve;
        }),
    );
    const rerender = await openMovable(DUE);
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    vi.mocked(api.getMemory).mockResolvedValue(other);
    rerender("deploy/window");
    await screen.findByText(other.value as string);
    attest(ATTESTED);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Marked still true; it is no longer due for a recheck.", "ok"),
    );
    expect(screen.getByText(other.value as string)).toBeVisible();
    expect(screen.queryByText(DUE.value as string)).toBeNull();
  });

  it("leaves the memory the drawer moved to when Verify answers after the move", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [] };
    const other: MemoryDetail = { ...plain, memory_id: "m-2", value: "the deploy runbook lives in the wiki" };
    let attest: (r: typeof ATTESTED) => void = () => {};
    vi.mocked(api.verifyMemory).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          attest = resolve;
        }),
    );
    const rerender = await openMovable(plain);
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Verify" }));
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    vi.mocked(api.getMemory).mockResolvedValue(other);
    rerender("deploy/window");
    await screen.findByText(other.value as string);
    attest(ATTESTED);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Verified as human:bob@example.com", "ok"));
    expect(screen.getByText(other.value as string)).toBeVisible();
    expect(screen.queryByText(plain.value as string)).toBeNull();
  });

  it("reads an unverified due memory again after More actions → Verify, so the banner goes", async () => {
    const unverified: MemoryDetail = { ...DUE, verification: "none", verified_by: "", verified_at: null };
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await openDrawer(unverified);
    expect(due()).toBeVisible();
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, recheck_at: "2026-12-17 08:00:00", recheck_due: false });
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Verify" }));
    await waitFor(() =>
      expect(api.verifyMemory).toHaveBeenCalledWith(row, "release/blocker", { revoke: false, ifMatchSha256: "abc" }),
    );
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
    expect(api.getMemory).toHaveBeenCalledTimes(2);
  });

  it("reads a due memory with no kept tags again after More actions → Pin, so the banner goes", async () => {
    await openDrawer(DUE);
    expect(due()).toBeVisible();
    vi.mocked(api.getMemory).mockResolvedValue({
      ...DUE,
      pinned: true,
      recheck_at: "2026-12-17 08:00:00",
      recheck_due: false,
    });
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Pin" }));
    await waitFor(() => expect(api.pinMemory).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
    expect(api.getMemory).toHaveBeenCalledTimes(2);
  });

  it("adds a tag to a due memory with its own recheck time, which leaves it due", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(api.setMemory).toHaveBeenCalledWith(
        row,
        "release/blocker",
        DUE.value,
        expect.objectContaining({
          tags: ["release", "ops"],
          recheckAt: "2026-12-09 15:00:00",
          recheckAfterSeconds: 604800,
        }),
      ),
    );
    expect(due()).toBeVisible();
  });

  it("sends the time a confirmation moved since the drawer read the memory", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue({
      ...DUE,
      tags: ["release"],
      recheck_at: "2026-12-23 15:00:00",
      recheck_due: false,
    });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(api.setMemory).toHaveBeenCalledWith(
        row,
        "release/blocker",
        DUE.value,
        expect.objectContaining({
          recheckAt: "2026-12-23 15:00:00",
          recheckAfterSeconds: 604800,
          ifMatchSha256: "abc",
        }),
      ),
    );
    // The drawer shows the time the save kept, so the banner goes.
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
  });

  it("refuses a tag or expiry change when the read before it finds other text of the row", async () => {
    const corrected: MemoryDetail = {
      ...DUE,
      tags: ["release"],
      value: "the release shipped",
      content_sha256: "def",
      recheck_at: "2026-12-23 15:00:00",
      recheck_due: false,
    };
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue(corrected);
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(await screen.findByText("the release shipped")).toBeInTheDocument();
    cleanup();
    vi.mocked(toast).mockClear();

    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue(corrected);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.setMemory).not.toHaveBeenCalled();
  });

  it("reads the memory again when the text changed after the read before a tag change", async () => {
    const refused = new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { current_sha256: "def" } });
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.setMemory).mockRejectedValueOnce(refused);
    vi.mocked(api.getMemory)
      .mockResolvedValueOnce({ ...DUE, tags: ["release"] })
      .mockResolvedValue({ ...DUE, tags: ["release"], value: "the release shipped", content_sha256: "def" });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(toastWithId).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
        refused,
      ),
    );
    expect(await screen.findByText("the release shipped")).toBeInTheDocument();
    expect(screen.queryByText("ops")).toBeNull();
  });

  it("takes back a refused tag change when the read after it fails too", async () => {
    const refused = new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { current_sha256: "def" } });
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.setMemory).mockRejectedValueOnce(refused);
    vi.mocked(api.getMemory)
      .mockResolvedValueOnce({ ...DUE, tags: ["release"] })
      .mockRejectedValue(new Error("network"));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(toastWithId).toHaveBeenCalledWith(expect.any(String), "info", refused));
    await waitFor(() => expect(screen.queryByText("ops")).toBeNull());
  });

  it("refuses a tag change when the read before it finds another row of the key", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, memory_id: "m-2", session_id: "s-2", tags: ["release"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.setMemory).not.toHaveBeenCalled();
  });

  it("sends a recheck time set since the drawer read a memory that had none", async () => {
    await openDrawer({
      ...DUE,
      tags: ["release"],
      recheck_at: null,
      recheck_after_seconds: undefined,
      recheck_due: false,
    });
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, tags: ["release"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(api.setMemory).toHaveBeenCalledWith(
        row,
        "release/blocker",
        DUE.value,
        expect.objectContaining({ recheckAt: "2026-12-09 15:00:00", recheckAfterSeconds: 604800 }),
      ),
    );
  });

  it("sends two tag changes in the order they were made", async () => {
    const tagged: MemoryDetail = { ...DUE, tags: ["release", "q3"] };
    await openDrawer(tagged);
    let answer: (d: MemoryDetail) => void = () => {};
    vi.mocked(api.getMemory).mockImplementationOnce(
      () =>
        new Promise<MemoryDetail>((resolve) => {
          answer = resolve;
        }),
    );
    vi.mocked(api.getMemory).mockResolvedValue(tagged);
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await userEvent.click(screen.getByRole("button", { name: "Remove q3" }));
    answer(tagged);
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls.map((c) => c[3]?.tags)).toEqual([
      ["release", "q3", "ops"],
      ["release", "ops"],
    ]);
  });

  it("keeps a later tag when the read after an earlier tag change answers last", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    let held: (d: MemoryDetail) => void = () => {};
    vi.mocked(api.getMemory)
      .mockResolvedValueOnce({ ...DUE, tags: ["release"] }) // before ops's write
      .mockImplementationOnce(
        () =>
          new Promise<MemoryDetail>((resolve) => {
            held = resolve; // after it, held
          }),
      )
      .mockResolvedValueOnce({ ...DUE, tags: ["release", "ops"] }) // before dev's write
      .mockResolvedValue({ ...DUE, tags: ["release", "ops", "dev"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(3));
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(5));
    held({ ...DUE, tags: ["release", "ops"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "support{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(3));
    expect(vi.mocked(api.setMemory).mock.calls.map((c) => c[3]?.tags)).toEqual([
      ["release", "ops"],
      ["release", "ops", "dev"],
      ["release", "ops", "dev", "support"],
    ]);
  });

  it("keeps a tag added while an expiry change waits for its read", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
    const answer = row.hold(); // the read before the expiry's write
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    // The tag change has its turn before the expiry's read answers.
    await new Promise((r) => setTimeout(r, 20));
    answer();
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls.map((c) => [c[3]?.tags, c[3]?.ttlSeconds])).toEqual([
      [["release"], 3600],
      [["release", "ops"], undefined],
    ]);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Expiry updated", "ok"));
    expect(screen.getByText("ops")).toBeVisible();
  });

  it("reads a memory with no recheck time after the tag edit its expiry change waited for", async () => {
    // No stage and no recheck time: a tag change alone reads nothing back.
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    const answer = row.hold(); // the read before the expiry's write
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    answer();
    // The expiry's write, ops's, and the read after both.
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByText("ops")).toBeVisible();
  });

  it("keeps a tag added while the read after Still true is out", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await openDrawer({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
    row.change(CONFIRMED);
    const answer = row.hold(); // the read after Still true
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    // ops's write, and the read after it.
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    answer();
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByText("ops")).toBeVisible();
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]?.tags).toEqual(["release", "ops", "dev"]);
    expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull();
  });

  it("keeps a tag added while Still true's attestation is out", async () => {
    let attest: (r: typeof ATTESTED) => void = () => {};
    vi.mocked(api.verifyMemory).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          attest = resolve;
        }),
    );
    await openDrawer({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    // ops's write, and the read after it.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(3));
    row.change(CONFIRMED);
    row.hold(); // the read after Still true, which never answers
    attest(ATTESTED);
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    expect(screen.getByText("ops")).toBeVisible();
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]?.tags).toEqual(["release", "ops", "dev"]);
  });

  it("keeps a tag on screen when an earlier read answers while its write waits", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await openDrawer({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
    row.change(CONFIRMED);
    const answer = row.hold(); // the read after Still true
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    const send = row.hold(); // the read before ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(3));
    answer();
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByText("ops")).toBeVisible();
    send();
    // ops's write, and the read after it, which shows the time Still true moved.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
    expect(screen.getByText("ops")).toBeVisible();
  });

  it("reads the memory for an earlier tag change when the later one fails", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    let held: (d: MemoryDetail) => void = () => {};
    vi.mocked(api.getMemory)
      .mockResolvedValueOnce({ ...DUE, tags: ["release"] })
      .mockImplementationOnce(
        () =>
          new Promise<MemoryDetail>((resolve) => {
            held = resolve;
          }),
      )
      .mockResolvedValueOnce({ ...DUE, tags: ["release", "ops"] })
      .mockResolvedValue({ ...DUE, tags: ["release", "ops"], recheck_at: "2026-12-23 15:00:00", recheck_due: false });
    vi.mocked(api.setMemory)
      .mockResolvedValueOnce({ version: 4, pinned: false })
      .mockRejectedValueOnce(new Error("network"));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(3));
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    // The failed change takes dev back and reads the memory that ops's write left.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(5));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
    expect(screen.queryByText("dev")).toBeNull();
    held({ ...DUE, tags: ["release"] });
    await waitFor(() => expect(screen.getByText("ops")).toBeVisible());
    expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull();
  });

  it("keeps a later tag change on screen when an earlier one fails after it was made", async () => {
    // No stage and no recheck time: a tag change alone reads nothing back.
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    let fail: (e: Error) => void = () => {};
    vi.mocked(api.setMemory)
      .mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            fail = reject;
          }),
      )
      .mockResolvedValueOnce({ version: 5, pinned: false });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    vi.mocked(api.getMemory).mockResolvedValue({ ...plain, tags: ["release", "ops", "dev"] });
    fail(new Error("network"));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]?.tags).toEqual(["release", "ops", "dev"]);
    // The row dev's write stored is read back, and shown.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    for (const tag of ["ops", "dev"]) expect(screen.getByText(tag)).toBeVisible();
  });

  it("reads the memory once when two tag changes are both refused over changed text", async () => {
    const corrected: MemoryDetail = { ...DUE, tags: ["release"], value: "the release shipped", content_sha256: "def" };
    await openDrawer({ ...DUE, tags: ["release"] });
    let held: (d: MemoryDetail) => void = () => {};
    vi.mocked(api.getMemory)
      .mockImplementationOnce(
        () =>
          new Promise<MemoryDetail>((resolve) => {
            held = resolve; // the read before ops's write
          }),
      )
      .mockResolvedValue(corrected);
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    held(corrected);
    expect(await screen.findByText("the release shipped")).toBeInTheDocument();
    // The drawer's read, the read before each change, and one read after both.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    expect(api.setMemory).not.toHaveBeenCalled();
  });

  it("leaves the memory the drawer moved to when a tag change fails after the move", async () => {
    const other: MemoryDetail = { ...DUE, memory_id: "m-2", value: "the deploy runbook lives in the wiki", tags: [] };
    let fail: (e: Error) => void = () => {};
    vi.mocked(api.setMemory).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          fail = reject;
        }),
    );
    const rerender = await openMovable({ ...DUE, tags: ["release"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    vi.mocked(api.getMemory).mockResolvedValue(other);
    rerender("deploy/window");
    await screen.findByText(other.value as string);
    fail(new Error("network"));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Tag update failed", expect.any(Error)));
    expect(screen.queryByText("release")).toBeNull();
    expect(screen.getByText(other.value as string)).toBeVisible();
  });

  it("changes the expiry of a due memory with its own recheck time", async () => {
    await openDrawer(DUE);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    await waitFor(() =>
      expect(api.setMemory).toHaveBeenCalledWith(
        row,
        "release/blocker",
        DUE.value,
        expect.objectContaining({ ttlSeconds: 3600, recheckAt: "2026-12-09 15:00:00", recheckAfterSeconds: 604800 }),
      ),
    );
  });

  it("says it in the Out of date row of a memory an event also marks, with one Still true", async () => {
    const events = await open({ ...DUE, events: [{ ...MERGED, marks: true }] });
    expect(
      within(events).getByText(
        "Due for a recheck since 2026-12-09: check it at its source, then mark it still true or edit it.",
      ),
    ).toBeVisible();
    expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Still true" })).toHaveLength(1);
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await userEvent.click(stillTrue(events));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Marked still true; the out-of-date label is cleared, and it is no longer due for a recheck.",
        "ok",
      ),
    );
  });

  it("shows a viewer Still true and Edit unavailable with the role they need", async () => {
    await openDrawer(DUE, bob, "viewer");
    for (const name of ["Still true", "Edit"]) {
      const button = within(due()).getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(W);
      await userEvent.click(button);
    }
    expect(api.verifyMemory).not.toHaveBeenCalled();
  });
});
