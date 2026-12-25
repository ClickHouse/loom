import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { ROLLOUT_LINE } from "../lib/errorWords";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { MemoryInspector, resetMemoryWrites } from "./MemoryInspector";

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
  recheck_due: false,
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
vi.mock("../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/decisionReview")>()),
  reviewDecision: vi.fn(),
}));
import * as api from "../api";
import { reviewDecision } from "../api/decisionReview";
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

/** The row as the server keeps it behind the drawer's reads and writes. A write, pin or
 *  attestation sent with a hash the row no longer has, or a write with a hash after a
 *  delete, is refused with 409; a write with none after a delete stores a live row again. A
 *  tag or expiry write stores its tags, its expiry and the recheck time it sends; one that
 *  sends no time, an attestation and a pin confirm the time (`CONFIRMED`); new text gets a
 *  new hash, which the write answers; a pin stores the kept tags it is sent, or else its
 *  tags. An undecided row's kept tags are its tags without `decision:proposed`, with
 *  `source_role:user`; a pin of them or an attestation decides it, and a decided row reads
 *  none. `hold`, `holdWrite`, `holdVerify` and `holdPin` keep the next read, write,
 *  attestation or pin out until the function they answer is called: a held read answers
 *  the row as it was when sent, the others land when released. */
function serve(start: MemoryDetail) {
  let stored = start;
  const confirm = () => (stored.recheck_at ? CONFIRMED : {});
  const adopted = (tags: string[]) => {
    const kept = tags.filter((t) => t !== "decision:proposed");
    return kept.includes("source_role:user") ? kept : [...kept, "source_role:user"];
  };
  const keep = (tags: string[]) => (stored.stage === "undecided" ? { tags, kept_tags: adopted(tags) } : { tags });
  const check = (sha?: string | null) => {
    if (sha && (sha !== stored.content_sha256 || !stored.found))
      throw new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        detail: { current_sha256: stored.content_sha256 },
      });
  };
  const write = (value: unknown, opts: Parameters<typeof api.setMemory>[3] = {}) => {
    check(opts.ifMatchSha256);
    if (!stored.found) stored = { ...stored, found: true };
    const kept = opts.recheckAt ? { recheck_at: opts.recheckAt, recheck_due: opts.recheckAt < TODAY } : confirm();
    const expiry = opts.ttlSeconds
      ? { expires_at: `in ${opts.ttlSeconds} s` }
      : opts.clearExpiry
        ? { expires_at: null }
        : {};
    const text = value === stored.value ? {} : { value, content_sha256: `${stored.content_sha256}+` };
    stored = { ...stored, ...keep(opts.tags ?? []), ...kept, ...expiry, ...text };
    return { version: 4, pinned: stored.pinned, content_sha256: stored.content_sha256 ?? undefined };
  };
  const attest = (sha?: string) => {
    check(sha);
    const { verified_by, verified_at, verification } = ATTESTED;
    const decided = stored.stage === "undecided" ? { stage: "decided" as const, kept_tags: [] } : {};
    stored = { ...stored, ...confirm(), ...decided, verified_by, verified_at, verification };
    return ATTESTED;
  };
  const pin = (row: MemoryDetail) => {
    check(row.content_sha256);
    const tags = row.kept_tags?.length ? row.kept_tags : (row.tags ?? []);
    const decided = row.kept_tags?.length ? { stage: "decided" as const, kept_tags: [] } : {};
    stored = { ...stored, ...keep(tags), ...decided, pinned: true, ...confirm() };
    return { version: 4, pinned: true };
  };
  vi.mocked(api.getMemory).mockImplementation(async () => stored);
  vi.mocked(api.setMemory).mockImplementation(async (_id, _key, value, opts) => write(value, opts));
  vi.mocked(api.verifyMemory).mockImplementation(async (_id, _key, opts) => attest(opts?.ifMatchSha256));
  vi.mocked(api.pinMemory).mockImplementation(async (_id, _key, row) => pin(row));
  vi.mocked(api.deleteMemory).mockImplementation(async () => {
    stored = { ...stored, found: false };
    return { tombstoned: true, version: 4 };
  });
  onTestFinished(() => {
    vi.mocked(api.setMemory).mockImplementation(async () => ({ version: 4, pinned: false }));
    vi.mocked(api.pinMemory).mockImplementation(async () => ({ version: 4, pinned: true }));
    vi.mocked(api.deleteMemory).mockImplementation(async () => ({ tombstoned: true, version: 4 }));
    vi.mocked(api.verifyMemory).mockReset();
  });
  // The next call of `fn` waits until the answered function is called, then does `land`.
  const holdNext = <A extends unknown[], R>(fn: (...args: A) => Promise<R>, land: (...args: A) => R) => {
    let release: () => void = () => {};
    vi.mocked(fn).mockImplementationOnce(
      (...args: A) =>
        new Promise<R>((resolve, reject) => {
          release = () => {
            try {
              resolve(land(...args));
            } catch (e) {
              reject(e);
            }
          };
        }),
    );
    return () => release();
  };
  return {
    stored: () => stored,
    change: (fields: Partial<MemoryDetail>) => {
      stored = { ...stored, ...fields };
    },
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
    holdWrite: () => holdNext(api.setMemory, (_id, _key, value, opts) => write(value, opts)),
    holdVerify: () => holdNext(api.verifyMemory, (_id, _key, opts) => attest(opts?.ifMatchSha256)),
    holdPin: () => holdNext(api.pinMemory, (_id, _key, row) => pin(row)),
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  resetMemoryWrites();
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

  it("keeps a pin on screen when a read sent before it answers last", async () => {
    const events = await open({ ...MARKED, tags: ["release"] });
    const row = serve({ ...MARKED, tags: ["release"] });
    row.change(CLEARED);
    const answer = row.hold(); // the read after Still true
    await userEvent.click(stillTrue(events));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    const lands = row.holdPin();
    const more = async () => {
      await userEvent.click(screen.getByRole("button", { name: "More actions" }));
      return within(await screen.findByRole("menu", { name: "More actions" }));
    };
    await userEvent.click((await more()).getByRole("menuitem", { name: "Pin" }));
    await waitFor(() => expect(api.pinMemory).toHaveBeenCalledTimes(1));
    // The older read answers while the pin is out: the drawer still shows the pin.
    answer();
    await new Promise((r) => setTimeout(r, 20));
    expect((await more()).getByRole("menuitem", { name: "Unpin" })).toBeVisible();
    await userEvent.keyboard("{Escape}");
    lands();
    // The pin reads the row in place of the read it dropped.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull());
    expect((await more()).getByRole("menuitem", { name: "Unpin" })).toBeVisible();
  });

  it("keeps an attestation on screen when a read sent before it answers last", async () => {
    // Kept tags: a pin reads the row back.
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"], kept_tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    const more = async () => {
      await userEvent.click(screen.getByRole("button", { name: "More actions" }));
      return within(await screen.findByRole("menu", { name: "More actions" }));
    };
    const lands = row.holdPin();
    await userEvent.click((await more()).getByRole("menuitem", { name: "Pin" }));
    await waitFor(() => expect(api.pinMemory).toHaveBeenCalledTimes(1));
    const answer = row.hold(); // the read after the pin
    lands();
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(3));
    await userEvent.click((await more()).getByRole("menuitem", { name: "Verify" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Verified as human:bob@example.com", "ok"));
    // Verify reads the row in place of the read it dropped.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    answer();
    await new Promise((r) => setTimeout(r, 20));
    expect((await more()).getByRole("menuitem", { name: "Remove verification" })).toBeVisible();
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
// What Still true leaves on a due memory: its next recheck time. A recheck time before
// TODAY is due.
const CONFIRMED = { recheck_at: "2026-12-17 08:00:00", recheck_due: false };
const TODAY = "2026-12-10";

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
    const decisions = useStore.getState().reviewDecisions;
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
    // The Review queue lists the due fact: its counts and its Other tab read again.
    expect(useStore.getState().reviewDecisions).toBe(decisions + 1);
  });

  // Fails when the done line says the recheck time moved on before a read of the row shows
  // it: a server a release behind, during a rolling upgrade, attests and leaves the time.
  it("says only the attestation while the read after Still true still finds the memory due", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await openDrawer(DUE);
    const decisions = useStore.getState().reviewDecisions;
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, version: 4, verified_at: ATTESTED.verified_at });
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Marked still true.", "ok"));
    expect(toast).toHaveBeenCalledTimes(1);
    expect(due()).toBeVisible();
    // The Review queue reads again, once, and its own read keeps the row.
    expect(useStore.getState().reviewDecisions).toBe(decisions + 1);
  });

  // Fails when a due fact Still true or an edit confirmed stays listed in the Review queue
  // because the drawer moved to another memory before the write answered: no read of the
  // row after it can say it is no longer due.
  for (const [action, act] of [
    ["Still true", async () => userEvent.click(within(due()).getByRole("button", { name: "Still true" }))],
    [
      "an edit",
      async () => {
        await userEvent.click(within(due()).getByRole("button", { name: "Edit" }));
        const box = screen.getByLabelText("Memory value");
        await userEvent.clear(box);
        await userEvent.type(box, "PR #4127 merged; the release is unblocked");
        await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
      },
    ],
  ] as const)
    it(`says the Review queue decision when the drawer moves on before ${action} answers`, async () => {
      const rerender = await openMovable(DUE);
      const stored = serve(DUE);
      const land = action === "Still true" ? stored.holdVerify() : stored.holdWrite();
      const decisions = useStore.getState().reviewDecisions;
      await act();
      await waitFor(() => expect(action === "Still true" ? api.verifyMemory : api.setMemory).toHaveBeenCalledTimes(1));
      const other: MemoryDetail = { ...DUE, memory_id: "m-2", value: "the deploy runbook lives in the wiki" };
      vi.mocked(api.getMemory).mockResolvedValue(other);
      rerender("deploy/window");
      await screen.findByText(other.value as string);
      land();
      await waitFor(() => expect(useStore.getState().reviewDecisions).toBe(decisions + 1));
      expect(screen.getByText(other.value as string)).toBeVisible();
    });

  // Fails when a read with no recheck state, from a server a release behind, or a read of
  // another writer's row of the key counts as the attested row no longer due.
  it.each([
    ["a server a release behind", { recheck_at: undefined, recheck_after_seconds: undefined, recheck_due: undefined }],
    ["another writer's row of the key", { memory_id: "m-2", agent: "ops-agent", recheck_due: false }],
  ])("says only the attestation when %s answers the read after Still true", async (_, read) => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await openDrawer(DUE);
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, ...read, version: 4 });
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Marked still true.", "ok"));
  });

  // Fails when the read's error comes before the attestation's line, or the line names the
  // recheck time a read never showed.
  it("says the attestation before a failed read after Still true", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    await openDrawer(DUE);
    vi.mocked(api.getMemory).mockRejectedValue(new Error("down"));
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Couldn't read the memory again", expect.any(Error), { read: true }),
    );
    expect(toast).toHaveBeenCalledWith("Marked still true.", "ok");
    expect(vi.mocked(toast).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(toastError).mock.invocationCallOrder[0],
    );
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
    // No read of the attested row follows, so nothing says its recheck time moved on.
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Marked still true.", "ok"));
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
    const decisions = useStore.getState().reviewDecisions;
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, recheck_at: "2026-12-17 08:00:00", recheck_due: false });
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Verify" }));
    await waitFor(() =>
      expect(api.verifyMemory).toHaveBeenCalledWith(row, "release/blocker", { revoke: false, ifMatchSha256: "abc" }),
    );
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
    expect(api.getMemory).toHaveBeenCalledTimes(2);
    // Confirmed: the Review queue's counts and its Other tab read again.
    expect(useStore.getState().reviewDecisions).toBe(decisions + 1);
  });

  // Fails when a due fact an edit confirms stays listed in the Review queue until the page
  // is loaded again: the read after the save finds it no longer due.
  it("says the Review queue decision when an edit confirms a due memory", async () => {
    await openDrawer(DUE);
    serve(DUE);
    const decisions = useStore.getState().reviewDecisions;
    await userEvent.click(within(due()).getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
    expect(useStore.getState().reviewDecisions).toBe(decisions + 1);
  });

  // Fails when a due fact deleted from the drawer stays listed, and counted, under the
  // Review queue's Other tab until the page is loaded again.
  it("says the Review queue decision when a due memory is deleted", async () => {
    await openDrawer(DUE);
    serve(DUE);
    const decisions = useStore.getState().reviewDecisions;
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(api.deleteMemory).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(useStore.getState().reviewDecisions).toBe(decisions + 1));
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
    // The drawer's read, the pin's read of the row it pins, and the read after it.
    expect(api.getMemory).toHaveBeenCalledTimes(3);
  });

  it("adds a tag to a due memory with its own recheck time, which leaves it due", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    const decisions = useStore.getState().reviewDecisions;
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
    // Still due: nothing in the Review queue changed.
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(3));
    expect(useStore.getState().reviewDecisions).toBe(decisions);
  });

  it("restates the row its read finds, validity and provenance included, on a tag or expiry change", async () => {
    // memory.set builds the version from its input: a change that left them out would serve
    // a fact past its valid_to as current again, and due, and reset its provenance.
    const stated: MemoryDetail = {
      ...DUE,
      tags: ["release"],
      valid_at: "2026-12-06 09:00:00",
      valid_to: "2026-12-08 09:00:00",
      confidence: 0.7,
      source_trace: "memory:team/vendor",
      source_class: "imported",
      sensitivity: "high",
      // Another writer restated the same text with another size bound since the drawer
      // read the row: the change keeps the bound the read finds.
      char_limit: 2000,
    };
    const kept = { row: stated, charLimit: 2000 };
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue(stated);
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(api.setMemory).toHaveBeenCalledWith(
        row,
        "release/blocker",
        DUE.value,
        expect.objectContaining({ tags: ["release", "ops"], ...kept }),
      ),
    );
    cleanup();
    vi.mocked(api.setMemory).mockClear();

    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue(stated);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    await waitFor(() =>
      expect(api.setMemory).toHaveBeenCalledWith(
        row,
        "release/blocker",
        DUE.value,
        expect.objectContaining({ ttlSeconds: 3600, ...kept }),
      ),
    );
  });

  it("refuses a tag or expiry change when the read before it does not answer the recheck time", async () => {
    // A server from before recheck times answers none of the three fields, the same row
    // and text otherwise: a write without the time would confirm it on a server that has it.
    const older: MemoryDetail = {
      ...DUE,
      tags: ["release"],
      recheck_at: undefined,
      recheck_after_seconds: undefined,
      recheck_due: undefined,
    };
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue(older);
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Tag update failed", new Error(ROLLOUT_LINE)));
    expect(api.setMemory).not.toHaveBeenCalled();
    expect(due()).toBeVisible();
    await waitFor(() => expect(screen.queryByText("ops")).toBeNull());
    cleanup();
    vi.mocked(toastError).mockClear();

    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockResolvedValue(older);
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Expiry update failed", new Error(ROLLOUT_LINE)));
    expect(api.setMemory).not.toHaveBeenCalled();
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

  it("says a failed read before a tag change failed, not that the memory changed", async () => {
    const down = new Error("network down");
    await openDrawer({ ...DUE, tags: ["release"] });
    vi.mocked(api.getMemory).mockRejectedValueOnce(down);
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Tag update failed", down));
    expect(toast).not.toHaveBeenCalledWith(
      "This memory changed since it was opened. Check the current content, then try again.",
      "info",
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
    const row = serve(tagged);
    const answer = row.hold(); // the read before ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await userEvent.click(screen.getByRole("button", { name: "Remove q3" }));
    answer();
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
    // Both writes sent the row's own time: it is still due, and keeps the hour.
    expect(row.stored()).toMatchObject({
      tags: ["release", "ops"],
      expires_at: "in 3600 s",
      recheck_at: DUE.recheck_at,
      recheck_due: true,
    });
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
    expect(row.stored()).toMatchObject({ tags: ["release", "ops"], expires_at: "in 3600 s" });
  });

  it("leaves a failed tag edit out of an expiry change made while it was out", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    let fail: (e: Error) => void = () => {};
    vi.mocked(api.setMemory).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          fail = reject;
        }),
    );
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    fail(new Error("network"));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Tag update failed", expect.any(Error)));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]).toMatchObject({ tags: ["release"], ttlSeconds: 3600 });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Expiry updated", "ok"));
    expect(row.stored().tags).toEqual(["release"]);
    expect(screen.queryByText("ops")).toBeNull();
  });

  it("keeps a tag added while the read after Still true is out", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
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

  it("writes a tag added while Still true's attestation is out after it, with the time it moved", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
    const attest = row.holdVerify();
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    const land = row.holdWrite(); // ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await new Promise((r) => setTimeout(r, 20));
    attest();
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    land();
    // The tag write read the row after the attestation: the time stays where it moved.
    await waitFor(() => expect(row.stored().tags).toEqual(["release", "ops"]));
    expect(row.stored()).toMatchObject(CONFIRMED);
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
    expect(screen.getByText("ops")).toBeVisible();
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]?.tags).toEqual(["release", "ops", "dev"]);
  });

  // Verify under More actions and Pin confirm the time as Still true does.
  for (const [action, item, held] of [
    ["Verify", "Verify", "holdVerify"],
    ["a pin", "Pin", "holdPin"],
  ] as const)
    it(`writes a tag added while ${action} is out after it, with the time it moved`, async () => {
      const unverified: MemoryDetail = { ...DUE, verification: "none", verified_by: "", verified_at: null };
      await openDrawer({ ...unverified, tags: ["release"] });
      const row = serve({ ...unverified, tags: ["release"] });
      const lands = row[held]();
      await userEvent.click(screen.getByRole("button", { name: "More actions" }));
      const menu = await screen.findByRole("menu", { name: "More actions" });
      await userEvent.click(within(menu).getByRole("menuitem", { name: item }));
      const land = row.holdWrite(); // ops's write
      await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
      await new Promise((r) => setTimeout(r, 20));
      lands();
      await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
      land();
      await waitFor(() => expect(row.stored().tags).toEqual(["release", "ops"]));
      expect(row.stored()).toMatchObject(CONFIRMED);
    });

  it("keeps a tag on screen when an earlier read answers while its write waits", async () => {
    await openDrawer({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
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

  it("writes a tag added while an edit's save is out with the text the save wrote", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const land = row.holdWrite(); // the save
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await new Promise((r) => setTimeout(r, 20));
    land();
    // The tag edit goes after the save, and its read finds the text the save wrote: it
    // restates that text, never the old one.
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1].slice(2)).toEqual([
      "PR #4127 merged; the release is unblocked",
      expect.objectContaining({ tags: ["release", "ops"], ifMatchSha256: "abc+" }),
    ]);
    expect(row.stored()).toMatchObject({
      value: "PR #4127 merged; the release is unblocked",
      tags: ["release", "ops"],
    });
    expect(await screen.findByText("PR #4127 merged; the release is unblocked")).toBeVisible();
    await waitFor(() => expect(screen.getByText("ops")).toBeVisible());
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("changed since it was opened"), "info");
  });

  // A pin and an expiry change made while the save is out restate the saved text too.
  for (const [action, choose] of [
    [
      "a pin",
      async () => {
        await userEvent.click(screen.getByRole("button", { name: "More actions" }));
        const menu = await screen.findByRole("menu", { name: "More actions" });
        await userEvent.click(within(menu).getByRole("menuitem", { name: "Pin" }));
      },
    ],
    [
      "an expiry change",
      async () => {
        await userEvent.click(screen.getByRole("button", { name: "Change" }));
        await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
      },
    ],
    [
      "a Verify",
      async () => {
        await userEvent.click(screen.getByRole("button", { name: "More actions" }));
        const menu = await screen.findByRole("menu", { name: "More actions" });
        await userEvent.click(within(menu).getByRole("menuitem", { name: "Verify" }));
      },
    ],
  ] as const)
    it(`restates the text an edit's save wrote for ${action} made while the save is out`, async () => {
      const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
      await openDrawer(plain);
      const row = serve(plain);
      await userEvent.click(screen.getByRole("button", { name: "Edit" }));
      const box = screen.getByLabelText("Memory value");
      await userEvent.clear(box);
      await userEvent.type(box, "PR #4127 merged; the release is unblocked");
      const land = row.holdWrite(); // the save
      await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
      await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
      await choose();
      await new Promise((r) => setTimeout(r, 20));
      land();
      const done = {
        "a pin": { pinned: true },
        "an expiry change": { expires_at: "in 3600 s" },
        "a Verify": { verification: "human" },
      };
      await waitFor(() => expect(row.stored()).toMatchObject(done[action]));
      expect(row.stored()).toMatchObject({ value: "PR #4127 merged; the release is unblocked", tags: ["release"] });
      expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("changed since it was opened"), "info");
    });

  it("attests the text an edit's save wrote for Still true clicked while the save is out", async () => {
    const shown: MemoryDetail = { ...DUE, tags: ["release"] };
    await openDrawer(shown);
    const row = serve(shown);
    await userEvent.click(within(due()).getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const land = row.holdWrite(); // the save
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(
      within(screen.getByRole("region", { name: "Due for a recheck" })).getByRole("button", { name: "Still true" }),
    );
    await new Promise((r) => setTimeout(r, 20));
    land();
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.verifyMemory).mock.calls[0][2]).toMatchObject({ revoke: false, ifMatchSha256: "abc+" });
    await waitFor(() =>
      expect(row.stored()).toMatchObject({ value: "PR #4127 merged; the release is unblocked", ...CONFIRMED }),
    );
    expect(toastWithId).not.toHaveBeenCalled();
  });

  it("reads a memory it comes back to after the tag write still out for it", async () => {
    const other: MemoryDetail = { ...DUE, memory_id: "m-2", value: "the deploy runbook lives in the wiki", tags: [] };
    const rerender = await openMovable({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
    const send = row.hold(); // the read before ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    vi.mocked(api.getMemory).mockImplementationOnce(async () => other);
    rerender("deploy/window");
    await screen.findByText(other.value as string);
    rerender("release/blocker");
    await new Promise((r) => setTimeout(r, 20));
    send();
    // The drawer's read of the memory goes after ops's write.
    await waitFor(() => expect(screen.getByText("ops")).toBeVisible());
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    await waitFor(() => expect(row.stored().tags).toEqual(["release", "ops", "dev"]));
  });

  it("adds a tag to the tags a pin and decide wrote while it was out", async () => {
    const undecided: MemoryDetail = {
      ...DUE,
      stage: "undecided",
      tags: ["x", "decision:proposed", "source_role:assistant"],
      kept_tags: ["x", "source_role:user"],
    };
    await openDrawer(undecided);
    const row = serve(undecided);
    const lands = row.holdPin();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Pin and decide" }));
    await waitFor(() => expect(api.pinMemory).toHaveBeenCalledTimes(1));
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    lands();
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    // The tag write applies its change to the tags the pin wrote: the row stays decided.
    expect(vi.mocked(api.setMemory).mock.calls[0][3]?.tags).toEqual(["x", "source_role:user", "ops"]);
    await waitFor(() => expect(row.stored().tags).toEqual(["x", "source_role:user", "ops"]));
  });

  it("saves the kept tags with a tag added just before the save of an undecided memory", async () => {
    const undecided: MemoryDetail = {
      ...MARKED,
      events: [],
      stage: "undecided",
      tags: ["x", "decision:proposed"],
      kept_tags: ["x"],
    };
    await openDrawer(undecided);
    const row = serve(undecided);
    const land = row.holdWrite(); // ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    land();
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]?.tags).toEqual(["x", "ops", "source_role:user"]);
    await waitFor(() => expect(row.stored().value).toBe("PR #4127 merged; the release is unblocked"));
    expect(row.stored().tags).toEqual(["x", "ops", "source_role:user"]);
  });

  it("shows a tag another writer added once a tag edit writes it", async () => {
    // No stage and no recheck time: a tag write that sends what the drawer shows reads nothing back.
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve({ ...plain, tags: ["release", "q3"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(row.stored().tags).toEqual(["release", "q3", "ops"]));
    expect(await screen.findByText("q3")).toBeVisible();
    expect(screen.getByText("ops")).toBeVisible();
  });

  it("saves an undecided memory that a Verify decided while the save waited as decided, with the tag changes made before", async () => {
    const undecided: MemoryDetail = {
      ...MARKED,
      events: [],
      memory_type: "preference",
      verification: "none",
      verified_by: "",
      verified_at: null,
      stage: "undecided",
      tags: ["source:codex", "source_role:assistant", "release"],
      kept_tags: ["source:codex", "release", "source_role:assistant", "source_role:user"],
    };
    await openDrawer(undecided);
    const row = serve(undecided);
    const land = row.holdWrite(); // ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Remove release" }));
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(
      within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Verify" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    land();
    // The attestation decided the old text, and the row then reads no kept tags: the save
    // decides the new text with the kept tags the drawer showed, ops added and release gone.
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(3));
    expect(api.verifyMemory).toHaveBeenCalledTimes(1);
    expect(vi.mocked(api.setMemory).mock.calls[2][3]?.tags).toEqual([
      "source:codex",
      "source_role:assistant",
      "source_role:user",
      "ops",
    ]);
    await waitFor(() => expect(row.stored().value).toBe("PR #4127 merged; the release is unblocked"));
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("changed since it was opened"), "info");
  });

  it("decides the new text with a tag another writer added while a Verify ahead of the save was out", async () => {
    const undecided: MemoryDetail = {
      ...MARKED,
      events: [],
      memory_type: "preference",
      verification: "none",
      verified_by: "",
      verified_at: null,
      stage: "undecided",
      tags: ["source:codex", "source_role:assistant"],
      kept_tags: ["source:codex", "source_role:assistant", "source_role:user"],
    };
    await openDrawer(undecided);
    const row = serve(undecided);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const attest = row.holdVerify();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(
      within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Verify" }),
    );
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    row.change({ tags: ["source:codex", "source_role:assistant", "q3"] });
    attest();
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.setMemory).mock.calls[0][3]?.tags).toEqual([
      "source:codex",
      "source_role:assistant",
      "source_role:user",
      "q3",
    ]);
  });

  // The wildcard drawer reads the key's newest row: a Verify's read can find another writer's.
  for (const [found, other] of [
    ["of another writer with the same text", { memory_id: "m-2", agent: "codex" }],
    [
      "of another writer with other text",
      { memory_id: "m-2", agent: "codex", value: "the release waits on QA", content_sha256: "def" },
    ],
    ["of another writer under the same id", { agent: "codex" }],
    // The row was deleted and its writer wrote the key again: a new row with the same text.
    ["of the same writer under a new id", { memory_id: "m-2" }],
  ] as const)
    it(`refuses a save once a Verify's read shows another row of the key ${found}`, async () => {
      const shown: MemoryDetail = {
        ...DUE,
        verification: "none",
        verified_by: "",
        verified_at: null,
        tags: ["release"],
      };
      await openDrawer(shown);
      const row = serve(shown);
      await userEvent.click(within(due()).getByRole("button", { name: "Edit" }));
      const box = screen.getByLabelText("Memory value");
      await userEvent.clear(box);
      await userEvent.type(box, "PR #4127 merged; the release is unblocked");
      const attest = row.holdVerify();
      await userEvent.click(screen.getByRole("button", { name: "More actions" }));
      await userEvent.click(
        within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Verify" }),
      );
      await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
      attest();
      row.change({ ...other, tags: ["ops"] });
      await waitFor(() => expect(screen.getByText("ops")).toBeVisible());
      await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(
          "This memory changed since it was opened. Check the current content, then try again.",
          "info",
        ),
      );
      expect(vi.mocked(api.verifyMemory).mock.calls[0][0]).toMatchObject({ agent: "claude-code" });
      expect(api.setMemory).not.toHaveBeenCalled();
      // The editor stays on the row it opened on: another writer's text is not shown as this one's.
      expect(screen.queryByText(/changed since the editor opened/)).toBeNull();
      expect(screen.getByLabelText("Memory value")).toHaveValue("PR #4127 merged; the release is unblocked");
    });

  // A save clicked while a Verify is still out passes the click's check; its own read then
  // finds another row of the key.
  for (const [found, other] of [
    ["of another writer", { memory_id: "m-2", agent: "codex" }],
    ["of another writer under the same id", { agent: "codex" }],
    ["of the same writer under a new id", { memory_id: "m-2" }],
  ] as const)
    it(`refuses a save queued behind a Verify whose read finds another row of the key ${found}`, async () => {
      const shown: MemoryDetail = {
        ...DUE,
        verification: "none",
        verified_by: "",
        verified_at: null,
        tags: ["release"],
      };
      await openDrawer(shown);
      const row = serve(shown);
      await userEvent.click(within(due()).getByRole("button", { name: "Edit" }));
      const box = screen.getByLabelText("Memory value");
      await userEvent.clear(box);
      await userEvent.type(box, "PR #4127 merged; the release is unblocked");
      const attest = row.holdVerify();
      await userEvent.click(screen.getByRole("button", { name: "More actions" }));
      await userEvent.click(
        within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Verify" }),
      );
      await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
      await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
      row.change({ ...other });
      attest();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(
          "This memory changed since it was opened. Check the current content, then try again.",
          "info",
        ),
      );
      expect(api.setMemory).not.toHaveBeenCalled();
      expect(screen.getByLabelText("Memory value")).toHaveValue("PR #4127 merged; the release is unblocked");
    });

  it("refuses a save while the drawer shows another writer's row, though the edited row reads as it was", async () => {
    const shown: MemoryDetail = { ...DUE, verification: "none", verified_by: "", verified_at: null, tags: ["release"] };
    await openDrawer(shown);
    const row = serve(shown);
    await userEvent.click(within(due()).getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const attest = row.holdVerify();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(
      within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Verify" }),
    );
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    attest();
    row.change({ memory_id: "m-2", agent: "codex", memory_type: "preference", tags: ["ops"] });
    await waitFor(() => expect(screen.getByText("ops")).toBeVisible());
    // The edited row is written again with its own text: the key's newest row is it again.
    row.change({ memory_id: "m-1", agent: "claude-code", memory_type: "semantic", tags: ["release"] });
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.setMemory).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Memory value")).toHaveValue("PR #4127 merged; the release is unblocked");
    // The refusal read the row again and shows the edited one: the next save writes it.
    await waitFor(() => expect(screen.getByText("release")).toBeVisible());
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.setMemory).mock.calls[0][0]).toMatchObject({ agent: "claude-code" });
  });

  it("verifies another writer's row the drawer shows after its own save with that row's text", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], verification: "none", tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const land = row.holdWrite(); // the save
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    land();
    // Another writer sets the old text on a row of its own, the key's newest: the read after
    // the save shows it.
    row.change({ memory_id: "m-2", agent: "codex", value: plain.value, content_sha256: "abc" });
    await waitFor(() => expect(screen.getByText(plain.value as string)).toBeVisible());
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(
      within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Verify" }),
    );
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.verifyMemory).mock.calls[0][2]).toMatchObject({ ifMatchSha256: "abc" });
    await waitFor(() => expect(row.stored().verification).toBe("human"));
  });

  it("saves the type and size bound of the row its read finds, not the ones shown", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"], char_limit: 500 };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    row.change({ memory_type: "preference", char_limit: 900 });
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.setMemory).mock.calls[0][3]).toMatchObject({ memoryType: "preference", charLimit: 900 });
  });

  it("refuses a save whose read answers after the memory was deleted", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const answer = row.hold(); // the save's read
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(row.stored().found).toBe(false));
    cleanup();
    answer();
    // The read answers the row as it was before the delete; the save holds to the text the
    // editor opened on, so the tombstone refuses it and no live row comes back.
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.setMemory).mock.calls[0][3]?.ifMatchSha256).toBe("abc");
    await waitFor(() =>
      expect(toastWithId).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
        expect.any(ApiError),
      ),
    );
    expect(row.stored()).toMatchObject({ found: false, value: plain.value });
  });

  it("refuses a save over text another writer saved after the editor opened, though the drawer read it since", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    row.change({ value: "the release waits on the security review", content_sha256: "def" });
    // A tag edit finds the other text: it is refused, and the drawer reads the row again.
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(3));
    vi.mocked(toast).mockClear();
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.setMemory).not.toHaveBeenCalled();
    expect(row.stored().value).toBe("the release waits on the security review");
  });

  it("refuses a save when the read before it fails, says the read failed, and saves on the next try", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const lost = new Error("network");
    vi.mocked(api.getMemory).mockRejectedValueOnce(lost);
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Save failed", lost, { read: true }));
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("changed since it was opened"), "info");
    expect(api.setMemory).not.toHaveBeenCalled();
    expect(row.stored().value).toBe(plain.value);
    expect(screen.getByLabelText("Memory value")).toHaveValue("PR #4127 merged; the release is unblocked");
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(row.stored().value).toBe("PR #4127 merged; the release is unblocked"));
  });

  it("refuses a save from an editor opened before the drawer read its own last save back, then saves once told", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    let box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const land = row.holdWrite(); // the first save
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    const answer = row.hold(); // the read after it
    land();
    await waitFor(() => expect(screen.queryByLabelText("Memory value")).toBeNull());
    // The drawer still shows the text before that save: the editor opens on it.
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    box = screen.getByLabelText("Memory value");
    expect(box).toHaveValue(plain.value as string);
    await userEvent.type(box, ", and QA signed off");
    answer();
    await new Promise((r) => setTimeout(r, 20));
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.setMemory).toHaveBeenCalledTimes(1);
    expect(row.stored().value).toBe("PR #4127 merged; the release is unblocked");
    // The editor shows what the row holds now above the draft, which it keeps; a save once
    // that is shown replaces it.
    expect(
      await screen.findByText(
        "This memory changed since the editor opened and now reads as below. Save new version replaces it.",
      ),
    ).toBeVisible();
    expect(screen.getByText("PR #4127 merged; the release is unblocked")).toBeVisible();
    expect(screen.getByLabelText("Memory value")).toHaveValue(`${plain.value}, and QA signed off`);
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]?.ifMatchSha256).toBe("abc+");
    expect(row.stored().value).toBe(`${plain.value}, and QA signed off`);
  });

  it("refuses a tag edit on another key whose row reads the text this drawer saved elsewhere", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    const move = await openMovable(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(screen.queryByLabelText("Memory value")).toBeNull());
    // Another key's row with the same id answers the text before that save, then the saved one.
    vi.mocked(api.getMemory).mockResolvedValueOnce(plain);
    move("release/blocker-copy");
    await screen.findByText(plain.value as string);
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.setMemory).toHaveBeenCalledTimes(1);
    expect(row.stored().tags).toEqual(["release"]);
  });

  it("forgets its own save once it shows it, so the saved text written back later is not its own", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    const saved = "PR #4127 merged; the release is unblocked";
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, saved);
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    expect(await screen.findByText(saved)).toBeVisible();
    // Another writer puts the old text back, and the drawer reads it after a refused tag edit.
    row.change({ value: plain.value, content_sha256: "abc" });
    await userEvent.type(screen.getByLabelText("Add a tag"), "q3{Enter}");
    expect(await screen.findByText(plain.value as string)).toBeVisible();
    // The saved text comes back by another hand: a tag edit made over the old text is refused.
    row.change({ value: saved, content_sha256: "abc+" });
    vi.mocked(toast).mockClear();
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.setMemory).toHaveBeenCalledTimes(1);
    expect(row.stored().tags).toEqual(["release"]);
  });

  it("forgets its own save once a visit's first read shows it", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    const saved = "PR #4127 merged; the release is unblocked";
    const move = await openMovable(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, saved);
    const land = row.holdWrite(); // the save
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    // The drawer moves off before the save answers, and comes back: its first read shows it.
    vi.mocked(api.getMemory).mockResolvedValueOnce({ ...plain, memory_id: "m-2", value: "the deploy window" });
    move("deploy/window");
    await screen.findByText("the deploy window");
    land();
    await new Promise((r) => setTimeout(r, 20));
    move("release/blocker");
    expect(await screen.findByText(saved)).toBeVisible();
    // Another writer puts the old text back, the drawer reads it, and the saved text returns.
    row.change({ value: plain.value, content_sha256: "abc" });
    await userEvent.type(screen.getByLabelText("Add a tag"), "q3{Enter}");
    expect(await screen.findByText(plain.value as string)).toBeVisible();
    row.change({ value: saved, content_sha256: "abc+" });
    vi.mocked(toast).mockClear();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(
      within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Pin" }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.pinMemory).not.toHaveBeenCalled();
  });

  it("refuses a pin made while a save is out when the save's answer names no hash", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    let land: () => void = () => {};
    vi.mocked(api.setMemory).mockImplementationOnce(async (_id, _key, value) => {
      await new Promise<void>((r) => {
        land = r;
      });
      row.change({ value, content_sha256: "abc+" });
      return { version: 4, pinned: false };
    });
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(
      within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Pin" }),
    );
    await new Promise((r) => setTimeout(r, 20));
    land();
    // Nothing says what the save wrote: the pin finds other text than it was made over.
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    expect(api.pinMemory).not.toHaveBeenCalled();
    expect(row.stored().pinned).toBe(false);
  });

  it("refuses a save that waited in turn when the memory was deleted meanwhile", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    const answer = row.hold(); // the read before an expiry change, which holds the queue
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "1 hour" }));
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(api.deleteMemory).toHaveBeenCalledTimes(1));
    answer();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
      ),
    );
    // The expiry's write is refused by its hash, and the save is never sent.
    await new Promise((r) => setTimeout(r, 20));
    expect(vi.mocked(api.setMemory).mock.calls.map((c) => c[2])).not.toContain(
      "PR #4127 merged; the release is unblocked",
    );
    expect(row.stored().found).toBe(false);
  });

  it("saves the tags a failed tag edit left on the row, not the ones the drawer showed", async () => {
    const plain: MemoryDetail = { ...MARKED, events: [], tags: ["release"] };
    await openDrawer(plain);
    const row = serve(plain);
    let fail: (e: Error) => void = () => {};
    vi.mocked(api.setMemory).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          fail = reject;
        }),
    );
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Memory value");
    await userEvent.clear(box);
    await userEvent.type(box, "PR #4127 merged; the release is unblocked");
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    fail(new Error("network"));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.setMemory).mock.calls[1][3]?.tags).toEqual(["release"]);
    await waitFor(() => expect(row.stored().value).toBe("PR #4127 merged; the release is unblocked"));
    expect(row.stored().tags).toEqual(["release"]);
  });

  it("writes a tag added while a review's Confirm is out after it, with the time it moved", async () => {
    const decision: MemoryDetail = {
      ...DUE,
      memory_type: "decision",
      origin: "recorded",
      tags: ["release"],
      review_actions: ["confirm"],
      review_refusals: {},
      review_refusal_text: {},
    };
    await openDrawer(decision);
    const row = serve(decision);
    let land: () => void = () => {};
    vi.mocked(reviewDecision).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          land = () => {
            row.change(CONFIRMED);
            resolve({ changed: true, memory_id: "m-1", namespace: "team", version: 4, content_sha256: "abc" } as never);
          };
        }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(reviewDecision).toHaveBeenCalledTimes(1));
    const write = row.holdWrite(); // ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await new Promise((r) => setTimeout(r, 20));
    land();
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    write();
    await waitFor(() => expect(row.stored().tags).toEqual(["release", "ops"]));
    expect(row.stored()).toMatchObject(CONFIRMED);
  });

  it("pins the tags a failed tag removal left on the row", async () => {
    const tagged: MemoryDetail = { ...MARKED, events: [], tags: ["release", "q3"] };
    await openDrawer(tagged);
    const row = serve(tagged);
    let fail: (e: Error) => void = () => {};
    vi.mocked(api.setMemory).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          fail = reject;
        }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Remove q3" }));
    await waitFor(() => expect(api.setMemory).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Pin" }));
    fail(new Error("network"));
    await waitFor(() => expect(api.pinMemory).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(row.stored().pinned).toBe(true));
    expect(row.stored().tags).toEqual(["release", "q3"]);
    expect(screen.getByText("q3")).toBeVisible();
  });

  it("leaves the memory the drawer moved to when a pin fails after the move", async () => {
    const other: MemoryDetail = { ...MARKED, events: [], memory_id: "m-2", value: "the deploy runbook", pinned: true };
    const rerender = await openMovable({ ...MARKED, events: [] });
    let fail: (e: Error) => void = () => {};
    vi.mocked(api.pinMemory).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          fail = reject;
        }),
    );
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(
      within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", { name: "Pin" }),
    );
    await waitFor(() => expect(api.pinMemory).toHaveBeenCalledTimes(1));
    vi.mocked(api.getMemory).mockResolvedValue(other);
    rerender("deploy/window");
    await screen.findByText("the deploy runbook");
    fail(new Error("network"));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Pin failed", expect.any(Error)));
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    const menu = await screen.findByRole("menu", { name: "More actions" });
    expect(within(menu).getByRole("menuitem", { name: "Unpin" })).toBeVisible();
  });

  it("reads a memory the drawer is opened on again after the tag write the closed one left out", async () => {
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, tags: ["release"] });
    useStore.setState({ authed: true, whoami: bob, myNamespaces: [grant("writer")], identity });
    const drawer = () => (
      <MemoryInspector identity={identity} memoryKey="release/blocker" onClose={() => {}} onChanged={() => {}} />
    );
    const first = render(drawer());
    await screen.findByText(DUE.value as string);
    const row = serve({ ...DUE, tags: ["release"] });
    const send = row.hold(); // the read before ops's write
    await userEvent.type(screen.getByLabelText("Add a tag"), "ops{Enter}");
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(2));
    first.unmount();
    render(drawer());
    await new Promise((r) => setTimeout(r, 20));
    send();
    // The new drawer's read goes after ops's write.
    await waitFor(() => expect(screen.getByText("ops")).toBeVisible());
    await userEvent.type(screen.getByLabelText("Add a tag"), "dev{Enter}");
    await waitFor(() => expect(row.stored().tags).toEqual(["release", "ops", "dev"]));
  });

  it("shows a memory it came back to while a read from the earlier visit is out", async () => {
    const other: MemoryDetail = { ...DUE, memory_id: "m-2", value: "the deploy runbook", recheck_due: false };
    const rerender = await openMovable({ ...DUE, tags: ["release"] });
    const row = serve({ ...DUE, tags: ["release"] });
    const attest = row.holdVerify();
    await userEvent.click(within(due()).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledTimes(1));
    vi.mocked(api.getMemory).mockImplementationOnce(async () => other);
    rerender("deploy/window");
    await screen.findByText("the deploy runbook");
    // The drawer's read of the memory it comes back to, and Still true's, sent after it: both
    // wait for the attestation.
    const load = row.hold();
    const after = row.hold();
    rerender("release/blocker");
    attest();
    await waitFor(() => expect(api.getMemory).toHaveBeenCalledTimes(4));
    load();
    // No read has shown the memory on this visit: the drawer's read shows it.
    expect(await screen.findByText(DUE.value as string)).toBeVisible();
    after();
    await waitFor(() => expect(screen.queryByRole("region", { name: "Due for a recheck" })).toBeNull());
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
    vi.mocked(api.getMemory).mockResolvedValue({ ...DUE, ...CONFIRMED, events: [{ ...MERGED, marks: false }] });
    await userEvent.click(stillTrue(events));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Marked still true; the out-of-date label is cleared, and it is no longer due for a recheck.",
        "ok",
      ),
    );
  });

  it("names the out-of-date label alone while the read after Still true still finds the memory due", async () => {
    const events = await open({ ...DUE, events: [{ ...MERGED, marks: true }] });
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    vi.mocked(api.getMemory).mockResolvedValue({
      ...DUE,
      version: 4,
      verified_at: ATTESTED.verified_at,
      events: [{ ...MERGED, marks: false }],
    });
    await userEvent.click(stillTrue(events));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Marked still true; the out-of-date label is cleared.", "ok"),
    );
    expect(await screen.findByRole("region", { name: "Due for a recheck" })).toBeVisible();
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
