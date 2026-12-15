import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type WhoAmI } from "../../api";
import {
  getLegalHold,
  listLegalHolds,
  releaseLegalHold,
  updateLegalHold,
  type LegalHold,
  type LegalHoldList,
  type WouldRun,
} from "../../api/legalHolds";
import { ToastViewport } from "../../components/Toast";
import { forgetPlacements } from "../../lib/legalHolds";
import { useStore } from "../../lib/state";
import { LegalHolds } from "./LegalHolds";

// The Legal holds page: the list of a namespace's holds (or, for an org admin, every
// namespace's), a hold's panel addressed by its namespace and id, and its release after a
// dry run of what the release lets run.

vi.mock("../../api/legalHolds", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/legalHolds")>()),
  listLegalHolds: vi.fn(),
  getLegalHold: vi.fn(),
  releaseLegalHold: vi.fn(),
  updateLegalHold: vi.fn(),
  placeLegalHold: vi.fn(),
}));

const admin = (roles: string[]): WhoAmI => ({
  authenticated: true,
  subject: "ana@acme.com",
  org: "acme",
  roles,
  namespaces: ["eng"],
});

const HOLD: LegalHold = {
  hold_id: "H-7",
  namespace: "eng",
  state: "active",
  reason: "Matter 2026-14",
  targets: [
    { kind: "source", value: "weekly-planning", source_state: "live", title: "" },
    { kind: "document", value: "docs://acme-msa.pdf", title: "Acme MSA" },
  ],
  placed_by: "human:ana@acme.com",
  placed_at: "2026-12-03T09:30:00Z",
  updated_by: "human:ana@acme.com",
  updated_at: "2026-12-03T09:30:00Z",
  released_by: "",
  released_at: null,
  coverage: [
    { target: "source:weekly-planning", documents: 31 },
    { target: "document:docs://acme-msa.pdf", documents: 1 },
  ],
  documents: 32,
};

const NOTHING: WouldRun = {
  deferred_deletions: {},
  decisions_deleted: 0,
  decisions_retired: 0,
  decisions_kept: 0,
  erasures: [],
  still_held: [],
  truncated: false,
  documents_let_go: 31,
  let_go_kept: [{ hold_id: "H-9", documents: 2 }],
  preview_sha256: "",
};

const WAITING: WouldRun = {
  ...NOTHING,
  deferred_deletions: { retention: 3 },
  let_go_kept: [],
  documents_let_go: 32,
  preview_sha256: "c".repeat(64),
};

const list = (holds: LegalHold[], extra: Partial<LegalHoldList> = {}): LegalHoldList => ({
  holds,
  next_cursor: null,
  partial: false,
  placement: "not_in_release",
  ...extra,
});

function seed(roles: string[] = ["USER"]) {
  act(() => {
    useStore.setState({
      authed: true,
      identity: { org: "acme", namespace: "eng", agent: "loom-ui" },
      whoami: admin(roles),
      deniedNamespace: null,
      view: "admin:legal_holds",
    });
  });
}

const page = () =>
  render(
    <>
      <LegalHolds />
      <ToastViewport />
    </>,
  );

beforeEach(() => {
  window.history.replaceState(null, "", "/admin/legal-holds");
  vi.mocked(getLegalHold).mockResolvedValue({ hold: HOLD, documents: [], next_cursor: null });
});

afterEach(() => {
  cleanup();
  forgetPlacements();
  vi.clearAllMocks();
});

describe("the list", () => {
  it("says a release that places no hold, with no New legal hold", async () => {
    seed();
    vi.mocked(listLegalHolds).mockResolvedValue(list([]));
    page();
    expect(await screen.findByText("No legal holds")).toBeInTheDocument();
    expect(screen.getByText(/can read and release legal holds but not place them/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "New legal hold…" })).toBeNull();
  });

  it("says when the holds could not be read, with Try again", async () => {
    seed();
    vi.mocked(listLegalHolds).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "HOLDS_UNREADABLE", message: "unread" }),
    );
    vi.mocked(listLegalHolds).mockResolvedValueOnce(list([HOLD]));
    const user = userEvent.setup();
    page();
    expect(
      await screen.findByText("Loom couldn't read this namespace's legal holds. Try again in a minute."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Covers 32 documents")).toBeInTheDocument();
  });

  it("lists every namespace for an org admin, says what it left out, and opens B's hold by its namespace", async () => {
    seed(["ORG_ADMIN"]);
    window.history.replaceState(null, "", "/admin/legal-holds?all=1");
    vi.mocked(listLegalHolds).mockResolvedValue(list([{ ...HOLD, hold_id: "H-1", namespace: "b" }], { partial: true }));
    const user = userEvent.setup();
    page();
    expect(await screen.findByRole("button", { name: "All namespaces" })).toBeInTheDocument();
    expect(
      await screen.findByText("Restricted namespaces and collections you aren't a member of are not listed."),
    ).toBeInTheDocument();
    expect(vi.mocked(listLegalHolds).mock.calls[0][1]).toMatchObject({ namespaces: ["*"] });
    await user.click(await screen.findByRole("button", { name: "Open legal hold H-1 in b" }));
    const query = new URLSearchParams(window.location.search);
    expect([query.get("hold"), query.get("hold_ns"), query.get("all")]).toEqual(["H-1", "b", "1"]);
    await waitFor(() =>
      expect(vi.mocked(getLegalHold)).toHaveBeenCalledWith(
        { org: "acme", namespace: "b" },
        { hold_id: "H-1", documents: true, limit: 100 },
        expect.anything(),
      ),
    );
    // One read per load: the answer with the documents carries the hold too.
    expect(vi.mocked(getLegalHold)).toHaveBeenCalledTimes(1);
  });
});

describe("a hold", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", "/admin/legal-holds?hold=H-7&hold_ns=eng");
  });

  it("names its namespace and matter, and a document target by its title", async () => {
    seed();
    page();
    expect(await screen.findByRole("heading", { level: 1, name: "H-7 · eng · Matter 2026-14" })).toBeInTheDocument();
    expect(screen.getByText("Acme MSA")).toBeInTheDocument();
    expect(screen.getByText("docs://acme-msa.pdf")).toBeInTheDocument();
  });

  it.each([
    ["open", true],
    ["not_in_release", false],
  ] as const)("offers Add targets only where a hold can be placed (%s)", async (placement, shown) => {
    seed();
    vi.mocked(listLegalHolds).mockResolvedValue(list([], { placement }));
    page();
    await screen.findByRole("heading", { level: 1, name: "H-7 · eng · Matter 2026-14" });
    await waitFor(() => expect(listLegalHolds).toHaveBeenCalled());
    if (shown) expect(await screen.findByRole("button", { name: "Add targets…" })).toBeInTheDocument();
    else expect(screen.queryByRole("button", { name: "Add targets…" })).toBeNull();
  });

  it("says a hold that is not there", async () => {
    seed();
    vi.mocked(getLegalHold).mockRejectedValue(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "no legal hold H-7 in eng" }),
    );
    page();
    expect(await screen.findByText("This legal hold doesn't exist in eng.")).toBeInTheDocument();
  });

  it("removes a target that lets nothing run without a confirm or a hash", async () => {
    seed();
    vi.mocked(updateLegalHold).mockResolvedValue({ hold: HOLD, would_run: NOTHING, changed: false });
    const user = userEvent.setup();
    page();
    await user.click(await screen.findByRole("button", { name: "Remove source weekly-planning from H-7" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      await within(dialog).findByText(
        "Its 31 documents are no longer preserved by H-7; H-9 still preserves 2 of them.",
      ),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Remove target" }));
    await waitFor(() => expect(vi.mocked(updateLegalHold)).toHaveBeenCalledTimes(2));
    const sent = vi.mocked(updateLegalHold).mock.calls[1][1];
    expect(sent).toEqual({
      hold_id: "H-7",
      remove_targets: [{ kind: "source", value: "weekly-planning" }],
    });
  });

  it("releases one that lets something run with the hold id typed and the dry run's hash", async () => {
    seed();
    vi.mocked(releaseLegalHold)
      .mockResolvedValueOnce({ released: false, would_run: WAITING, hold: HOLD })
      .mockResolvedValueOnce({ released: true, would_run: { ...WAITING, preview_sha256: "" }, hold: HOLD });
    const user = userEvent.setup();
    page();
    await user.click(await screen.findByRole("button", { name: "Release…" }));
    const dialog = await screen.findByRole("dialog", { name: "Release legal hold H-7 · eng · Matter 2026-14?" });
    const go = await within(dialog).findByRole("button", { name: "Release and delete" });
    expect(go).toBeDisabled();
    await user.type(within(dialog).getByLabelText("Type H-7 to confirm"), "h-7");
    await user.click(go);
    await waitFor(() => expect(vi.mocked(releaseLegalHold)).toHaveBeenCalledTimes(2));
    expect(vi.mocked(releaseLegalHold).mock.calls[1][1]).toEqual({
      hold_id: "H-7",
      confirm: "H-7",
      preview_sha256: "c".repeat(64),
    });
  });

  it("previews again when what the release lets run changed", async () => {
    seed();
    vi.mocked(releaseLegalHold)
      .mockResolvedValueOnce({ released: false, would_run: WAITING, hold: HOLD })
      .mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "PRECONDITION_FAILED",
          message: "stale",
          detail: { reason: "preview_stale", would_run: WAITING },
        }),
      )
      .mockResolvedValueOnce({
        released: false,
        would_run: { ...WAITING, deferred_deletions: { retention: 4 }, preview_sha256: "d".repeat(64) },
        hold: HOLD,
      });
    const user = userEvent.setup();
    page();
    await user.click(await screen.findByRole("button", { name: "Release…" }));
    const dialog = await screen.findByRole("dialog");
    await user.type(await within(dialog).findByLabelText("Type H-7 to confirm"), "H-7");
    await user.click(within(dialog).getByRole("button", { name: "Release and delete" }));
    expect(
      await within(dialog).findByText(
        "What this change lets run changed since the preview. Review the new counts and confirm again.",
      ),
    ).toBeInTheDocument();
    await waitFor(() => expect(vi.mocked(releaseLegalHold)).toHaveBeenCalledTimes(3));
    expect(vi.mocked(releaseLegalHold).mock.calls[2][1]).toEqual({ hold_id: "H-7", dry_run: true });
    expect(await within(dialog).findByLabelText("Type H-7 to confirm")).toHaveValue("");
  });
});
