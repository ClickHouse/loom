// The memory drawer for a write drawn from restricted items. A row kept in the caller's own
// scope says so, and, on its own label view's `can_share`, offers Share with the readers its
// items admit, whose dry run states the count before the confirm. Before an edit is saved,
// its dry run says when it would be kept, and offers the same saves as Add memory: Publish
// runs Save's checks first, and Request publication asks for the row the save kept.
import { cleanup, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, setMemory, type MemoryDetail, type MyNamespaceEntry, type WhoAmI } from "../api";
import {
  confirmWriteDisclosure,
  previewOutcome,
  previewWriteDisclosure,
  shareKept,
  type DisclosurePreview,
  type LabelView,
  type OutcomeAnswer,
} from "../api/labels";
import { publicationRequest } from "../api/publication";
import { ApiError } from "../lib/errors";
import { keptRowLine, keptSaveNotice, REQUEST_PUBLICATION, SAVE_LABELLED, SHARE_KEPT } from "../lib/labelWords";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { renderAsRoles, ROLE_NAMESPACE } from "../test/renderAsRoles";
import { render } from "../test/rtl";
import { SHARE_GONE } from "./KeptShare";
import { MemoryInspector } from "./MemoryInspector";
// Loaded with the file: the drawer imports both on first use, and a test's time bound is not
// for that first load.
import "./PublishDialog";
import "./RequestPublicationDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  setMemory: vi.fn(),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../api/labels", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/labels")>()),
  shareKept: vi.fn(),
  previewOutcome: vi.fn(),
  previewWriteDisclosure: vi.fn(),
  confirmWriteDisclosure: vi.fn(),
}));
vi.mock("../api/publication", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/publication")>()),
  publicationRequest: vi.fn(),
}));
vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
}));
import { toast } from "./Toast";

const ID = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192";
const label = (over: Partial<LabelView> = {}): LabelView => ({
  namespaces: [],
  person_only: true,
  lapsed: [],
  ...over,
});
const memory = (l: LabelView) =>
  ({
    found: true,
    memory_id: ID,
    memory_key: "launch_plan",
    value: "The launch moves to May.",
    memory_type: "semantic",
    confidence: 1,
    version: 1,
    pinned: false,
    tags: [],
    agent: "-",
    user_id: "-",
    session_id: "-",
    created_at: "2026-03-01T10:00:00Z",
    updated_at: "2026-03-01T10:00:00Z",
    label: l,
  }) as MemoryDetail;
const who: WhoAmI = { authenticated: true, subject: "ada@example.com", org: "dev", roles: ["USER"] };
const writer: MyNamespaceEntry = {
  namespace: ROLE_NAMESPACE,
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const identity = { org: "dev", namespace: ROLE_NAMESPACE, agent: "loom-ui" };
type ShareAnswer = Awaited<ReturnType<typeof shareKept>>;
const count = (over: Partial<ShareAnswer> = {}): ShareAnswer => ({
  withheld: null,
  withheld_from_readers: null,
  updated: false,
  dry_run: true,
  ...over,
});

const drawer = () => (
  <MemoryInspector identity={identity} memoryKey="launch_plan" onClose={() => {}} onChanged={() => {}} />
);

function mount(l: LabelView) {
  vi.mocked(getMemory).mockResolvedValue(memory(l));
  useStore.setState({ authed: true, whoami: who, myNamespaces: [writer], identity });
  render(drawer());
}

async function openShare(): Promise<HTMLElement> {
  await userEvent.click(await screen.findByRole("button", { name: SHARE_KEPT }));
  return screen.findByRole("dialog", { name: SHARE_KEPT });
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  invalidateShared();
  sessionStorage.clear();
  vi.mocked(previewOutcome).mockResolvedValue({ withheld: null, withheld_from_readers: null });
  vi.mocked(publicationRequest).mockResolvedValue({ found: true, requested: false, holders: [], request: null });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, identity: null, myNamespaces: [] });
});

describe("Share in the memory drawer", () => {
  it.each([
    [count({ withheld_from_readers: 1 }), "1 reader of team will not see it; the others will."],
    [count({ withheld_from_readers: 3 }), "3 readers of team will not see it; the others will."],
    [
      count({
        withheld: { reason: "labelled", message: "", kept_in: null, ways_forward: [], items: null },
      }),
      "Shares with the readers of team that every item's list admits.",
    ],
    [count(), "Every reader of team will see it."],
  ])("states the count before the confirm, then shares (%#)", async (answer, line) => {
    vi.mocked(shareKept)
      .mockResolvedValueOnce(answer)
      .mockResolvedValueOnce(count({ updated: true, dry_run: false }));
    mount(label({ can_share: true }));
    expect(await screen.findByText(keptRowLine("team"))).toBeInTheDocument();
    const dialog = await openShare();
    expect(await within(dialog).findByText(line)).toBeVisible();
    expect(shareKept).toHaveBeenCalledTimes(1);
    expect(shareKept).toHaveBeenCalledWith("dev", ID, true, expect.any(AbortSignal));

    await userEvent.click(within(dialog).getByRole("button", { name: "Share" }));
    await waitFor(() => expect(shareKept).toHaveBeenLastCalledWith("dev", ID, false));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: SHARE_KEPT })).toBeNull());
    expect(toast).toHaveBeenCalledWith("Shared launch_plan with the readers its items admit", "ok");
    expect(getMemory).toHaveBeenCalledTimes(2);
  });

  it("says a row no longer kept for the caller is shared with no one", async () => {
    vi.mocked(shareKept).mockResolvedValueOnce(count({ dry_run: false }));
    mount(label({ can_share: true }));
    const dialog = await openShare();
    expect(await within(dialog).findByText(SHARE_GONE)).toBeVisible();
    expect(within(dialog).queryByRole("button", { name: "Share" })).toBeNull();
  });

  it("shows the refused dry run, and no Share", async () => {
    vi.mocked(shareKept).mockRejectedValueOnce(new ApiError({ status: 400, message: "too many items" }));
    mount(label({ can_share: true }));
    const dialog = await openShare();
    expect(await within(dialog).findByRole("alert")).toBeVisible();
    expect(within(dialog).queryByRole("button", { name: "Share" })).toBeNull();
  });

  it("offers Share from the row's label view alone, to every role", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_share: true })));
    await renderAsRoles(drawer, ["viewer", "writer", "admin", "org_admin"], async (_role, view) => {
      expect(await view.findByRole("button", { name: SHARE_KEPT })).toBeInTheDocument();
    });
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_share: false })));
    await renderAsRoles(drawer, ["writer", "admin"], async (_role, view) => {
      await view.findByText("The launch moves to May.");
      expect(view.queryByRole("button", { name: SHARE_KEPT })).toBeNull();
      expect(view.queryByText(keptRowLine("team"))).toBeNull();
    });
  });

  it("says a row it cannot share but may ask to publish is kept, without Share", async () => {
    mount(label({ can_share: false, can_request_publication: true }));
    expect(await screen.findByText(keptRowLine("team"))).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: SHARE_KEPT })).toBeNull();
  });
});

describe("An edit in the memory drawer", () => {
  const refused = new ApiError({ status: 403, detail: { reason: "disclosure_not_allowed" } });
  const preview: DisclosurePreview = {
    items: ["Q3 plan"],
    item_count: 1,
    target_readers: 12,
    newly_reading: 3,
    readers_over: null,
    preview_sha256: "a".repeat(64),
  };
  const kept: OutcomeAnswer = {
    withheld: {
      reason: "kept",
      message: "",
      kept_in: { namespace: "team~derived", user_id: "user:ada@example.com#kept" },
      ways_forward: [],
      items: ["Q3 plan"],
      items_total: 1,
    },
    withheld_from_readers: null,
  };

  it("says before the save that it would be kept, and saves it for the readers its items admit", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(previewWriteDisclosure).mockRejectedValue(refused);
    vi.mocked(setMemory).mockResolvedValue({ version: 2, pinned: false, withheld_from_readers: 4 });
    mount(label());
    await screen.findByText("The launch moves to May.");
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(await screen.findByText(keptSaveNotice(kept.withheld!, "team"))).toBeInTheDocument();
    expect(previewOutcome).toHaveBeenCalledTimes(1);
    expect(vi.mocked(previewOutcome).mock.calls[0][0]).toMatchObject({
      namespace: "team",
      memory_key: "launch_plan",
      value: "The launch moves to May.",
    });

    await userEvent.type(await screen.findByLabelText("Memory value"), " Then June.");
    await userEvent.click(screen.getByRole("button", { name: SAVE_LABELLED }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0][3]).toMatchObject({ labelled: true });
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.stringContaining("Saved for the readers its items admit: 4 readers of team will not see it."),
        "ok",
      ),
    );
    // A text edit sends no other dry run.
    expect(previewOutcome).toHaveBeenCalledTimes(1);
  });

  // Fails when Publish skips Save's checks: the object would be replaced by a string.
  it("refuses a Publish of text that is no JSON over a stored object, as Save does", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(previewWriteDisclosure).mockResolvedValue(preview);
    vi.mocked(getMemory).mockResolvedValue({ ...memory(label()), value: { launch: "May" } });
    useStore.setState({ authed: true, whoami: who, myNamespaces: [writer], identity });
    render(drawer());
    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const publish = await screen.findByRole("button", { name: "Publish to team…" });
    const value = screen.getByLabelText("Memory value");
    await userEvent.clear(value);
    await userEvent.type(value, "The launch moves to May.");
    await userEvent.click(publish);
    expect(value).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByRole("dialog", { name: "Publish to team" })).toBeNull();
    expect(previewWriteDisclosure).toHaveBeenCalledTimes(1);
    expect(confirmWriteDisclosure).not.toHaveBeenCalled();
    expect(setMemory).not.toHaveBeenCalled();
  });

  it("publishes the edit before its save, on the preview its dry run read", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(previewWriteDisclosure).mockResolvedValue(preview);
    vi.mocked(confirmWriteDisclosure).mockResolvedValue(5);
    mount(label());
    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const publish = await screen.findByRole("button", { name: "Publish to team…" });
    await userEvent.type(screen.getByLabelText("Memory value"), " Then June.");
    await userEvent.click(publish);
    const dialog = await screen.findByRole("dialog", { name: "Publish to team" });
    expect(within(dialog).getByText("12 people read team; 3 of them will read it for the first time.")).toBeVisible();
    await userEvent.click(within(dialog).getByRole("button", { name: "Publish to team" }));
    await waitFor(() =>
      expect(confirmWriteDisclosure).toHaveBeenCalledWith(
        expect.objectContaining({ namespace: "team", value: "The launch moves to May. Then June." }),
        preview,
      ),
    );
    expect(previewWriteDisclosure).toHaveBeenCalledTimes(1);
    expect(setMemory).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByLabelText("Memory value")).toBeNull());
  });

  // The kept row is filed under its person's `user_id`; the drawer reads the edited row's
  // identity again, which serves another version of the key.
  it("asks for the publication of the row the save kept", async () => {
    const KEPT_ID = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f7081ff";
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(previewWriteDisclosure).mockRejectedValue(refused);
    vi.mocked(setMemory).mockResolvedValue({ version: 2, pinned: false, memory_id: KEPT_ID, withheld: kept.withheld });
    mount(label());
    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    await userEvent.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    expect(await screen.findByRole("dialog", { name: "Request publication" })).toBeInTheDocument();
    expect(vi.mocked(setMemory).mock.calls[0][3]).not.toHaveProperty("labelled", true);
    await waitFor(() =>
      expect(publicationRequest).toHaveBeenCalledWith("dev", KEPT_ID, "team", true, expect.any(AbortSignal)),
    );
    expect(vi.mocked(publicationRequest).mock.calls.every(([, id]) => id === KEPT_ID)).toBe(true);
  });
});
