/**
 * Add memory, for a write drawn from restricted items: its dry run says before the save that
 * it would be kept in the person's own scope, naming the items, and offers to save it for the
 * readers its items admit, and to publish it, or to request its publication where the person
 * cannot publish. The dry run goes once the form first holds a write, then once per change of
 * the target or the key, never on a text edit or the submit. The write's own answer says
 * where it went.
 */
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setMemory: vi.fn(),
  getMemory: vi.fn(),
  getMemoryById: vi.fn(),
  getNamespace: vi.fn(async () => ({ writer_proposals: "off" })),
}));
vi.mock("../api/labels", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/labels")>()),
  previewOutcome: vi.fn(),
  previewWriteDisclosure: vi.fn(),
  confirmWriteDisclosure: vi.fn(),
}));
vi.mock("../lib/tagVocabulary", () => ({ sharedTagVocabulary: vi.fn(async () => []) }));
vi.mock("../lib/errorWords", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/errorWords")>()),
  toastCommitted: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastWithId: vi.fn(),
  toastErrorLine: vi.fn(),
}));
import { setMemory, type Identity } from "../api";
import {
  confirmWriteDisclosure,
  previewOutcome,
  previewWriteDisclosure,
  type DisclosurePreview,
  type OutcomeAnswer,
  type Withheld,
} from "../api/labels";
import { ApiError } from "../lib/errors";
import { keptRowLine, keptSaveNotice, REQUEST_PUBLICATION, SAVE_LABELLED } from "../lib/labelWords";
import { useStore } from "../lib/state";
import { DRY_RUN_WAIT_MS } from "../lib/useOutcomeDryRun";
import { renderAsRoles } from "../test/renderAsRoles";
import { CHANGED } from "../components/PublishDialog";
import { AddMemoryDialog } from "./AddMemoryDialog";

const identity: Identity = { org: "acme", namespace: "team", agent: "loom-ui" };

const withheld = (over: Partial<Withheld> = {}): Withheld => ({
  reason: "kept",
  message: "Kept in your own scope.",
  kept_in: { namespace: "team~derived", user_id: "user:o@example.com#kept" },
  ways_forward: [],
  items: ["Q3 plan", "Pricing notes", "Board deck", "Hiring list"],
  items_total: 6,
  ...over,
});
const kept: OutcomeAnswer = { withheld: withheld(), withheld_from_readers: null };
const NONE: OutcomeAnswer = { withheld: null, withheld_from_readers: null };
const preview: DisclosurePreview = {
  items: ["Q3 plan"],
  item_count: 1,
  target_readers: 12,
  newly_reading: 3,
  readers_over: null,
  preview_sha256: "a".repeat(64),
};
const refused = new ApiError({ status: 403, detail: { reason: "disclosure_not_allowed" } });

/** Past the dry run's wait, and its answer. */
const settle = () => act(() => new Promise((done) => setTimeout(done, DRY_RUN_WAIT_MS + 100)));

function mount(namespace = identity.namespace) {
  const props = { open: true, onOpenChange: vi.fn(), onAdded: vi.fn() };
  const view = render(<AddMemoryDialog {...props} identity={{ ...identity, namespace }} />);
  return { ...props, ...view, user: userEvent.setup() };
}

async function fill(user: ReturnType<typeof userEvent.setup>, key = "coffee_pref", value = "oat milk") {
  await user.type(screen.getByLabelText("Key"), key);
  await user.type(screen.getByLabelText("Value"), value);
}

const sentBodies = () => vi.mocked(previewOutcome).mock.calls.map(([body]) => body);

beforeEach(() => {
  vi.mocked(previewOutcome).mockResolvedValue(NONE);
  vi.mocked(previewWriteDisclosure).mockRejectedValue(refused);
  vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null, identity: null, myNamespaces: [] });
});

describe("AddMemoryDialog dry run", () => {
  it("asks once the form first holds a write, then once per target or key change, never on text or submit", async () => {
    const { user, rerender, onOpenChange, onAdded } = mount();
    await user.type(screen.getByLabelText("Key"), "coffee_pref");
    await settle();
    expect(previewOutcome).not.toHaveBeenCalled();

    await user.type(screen.getByLabelText("Value"), "oat");
    await settle();
    expect(sentBodies()).toEqual([
      expect.objectContaining({ namespace: "team", memory_key: "coffee_pref", value: "oat" }),
    ]);
    expect(sentBodies()[0]).not.toHaveProperty("per_item_outcome");

    await user.type(screen.getByLabelText("Value"), " milk");
    await settle();
    expect(previewOutcome).toHaveBeenCalledTimes(1);

    // Each keystroke of the key restarts the wait: one dry run for the key as last typed.
    await user.type(screen.getByLabelText("Key"), "_v2");
    await settle();
    expect(sentBodies()).toHaveLength(2);
    expect(sentBodies()[1]).toMatchObject({ memory_key: "coffee_pref_v2", value: "oat milk" });

    rerender(
      <AddMemoryDialog
        open
        onOpenChange={onOpenChange}
        onAdded={onAdded}
        identity={{ ...identity, namespace: "ops" }}
      />,
    );
    await settle();
    expect(sentBodies()).toHaveLength(3);
    expect(sentBodies()[2]).toMatchObject({ namespace: "ops", memory_key: "coffee_pref_v2" });

    await user.click(screen.getByRole("button", { name: "Add memory" }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    await settle();
    expect(previewOutcome).toHaveBeenCalledTimes(3);
  });

  it("asks nothing for a note kept private", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "o@example.com", private_notes: { available: true, why: "", fix: "" } },
    });
    const { user } = mount();
    await user.click(screen.getByRole("switch", { name: "Private" }));
    await fill(user);
    await settle();
    expect(previewOutcome).not.toHaveBeenCalled();
  });

  it("names the items, and saves for the readers its items admit on request", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, withheld_from_readers: 2 });
    const { user, onAdded } = mount();
    await fill(user);
    expect(await screen.findByText(keptSaveNotice(withheld(), "team"))).toBeInTheDocument();
    expect(screen.getByText(/Q3 plan, Pricing notes, Board deck and 3 more/)).toBeInTheDocument();
    await waitFor(() => expect(previewWriteDisclosure).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole("button", { name: REQUEST_PUBLICATION })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Publish to/ })).toBeNull();

    await user.click(screen.getByRole("button", { name: SAVE_LABELLED }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0][3]).toMatchObject({ labelled: true });
    // The write's own answer says where it went.
    expect(
      await screen.findByText("Saved for the readers its items admit: 2 readers of team will not see it."),
    ).toBeInTheDocument();
    expect(onAdded).toHaveBeenCalledTimes(1);
  });

  it("names no item the server does not name", async () => {
    vi.mocked(previewOutcome).mockResolvedValue({ ...kept, withheld: withheld({ items: null, items_total: null }) });
    const { user } = mount();
    await fill(user);
    expect(
      await screen.findByText(
        "Saves privately, for you only: it draws on items that not every reader of team may open.",
      ),
    ).toBeInTheDocument();
  });

  it("offers Publish where the person could publish, and previews the new write's publication", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(previewWriteDisclosure).mockResolvedValue(preview);
    vi.mocked(confirmWriteDisclosure).mockResolvedValue(2);
    const { user, onAdded, onOpenChange } = mount();
    await fill(user);
    await user.click(await screen.findByRole("button", { name: "Publish to team…" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish to team" });
    expect(screen.queryByRole("button", { name: REQUEST_PUBLICATION })).toBeNull();
    // The dialog opens on the preview the dry run read: no second reader expansion.
    expect(within(dialog).getByText("12 people read team; 3 of them will read it for the first time.")).toBeVisible();
    expect(previewWriteDisclosure).toHaveBeenCalledTimes(1);
    expect(vi.mocked(previewWriteDisclosure).mock.calls[0][0]).toMatchObject({
      namespace: "team",
      memory_key: "coffee_pref",
    });
    await user.click(await within(dialog).findByRole("button", { name: "Publish to team" }));
    await waitFor(() =>
      expect(confirmWriteDisclosure).toHaveBeenCalledWith(expect.objectContaining({ value: "oat milk" }), preview),
    );
    expect(setMemory).not.toHaveBeenCalled();
    expect(onAdded).toHaveBeenCalled();
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  // The dry run's preview may be stale by the confirm: its hash refuses it, and the dialog
  // reads the preview again for the person to review.
  it("reads the preview again when the dry run's went stale", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(previewWriteDisclosure).mockResolvedValue(preview);
    vi.mocked(confirmWriteDisclosure).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { reason: "preview_changed" } }),
    );
    const { user } = mount();
    await fill(user);
    await user.click(await screen.findByRole("button", { name: "Publish to team…" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish to team" });
    await user.click(within(dialog).getByRole("button", { name: "Publish to team" }));
    expect(await within(dialog).findByText(CHANGED)).toBeVisible();
    await waitFor(() => expect(previewWriteDisclosure).toHaveBeenCalledTimes(2));
  });

  it("saves it kept, then asks for the stored row's publication", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    vi.mocked(setMemory).mockResolvedValue({ version: 1, pinned: false, memory_id: "m1", withheld: withheld() });
    const { user } = mount();
    await fill(user);
    await user.click(await screen.findByRole("button", { name: REQUEST_PUBLICATION }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0][3]).not.toHaveProperty("labelled");
    expect(await screen.findByText(keptRowLine("team"))).toBeInTheDocument();
    expect(await screen.findByRole("dialog", { name: "Request publication" })).toBeInTheDocument();
  });

  it("shows no notice for a labelled write whose outside readers cannot be counted", async () => {
    vi.mocked(previewOutcome).mockResolvedValue({ withheld: withheld({ kept_in: null }), withheld_from_readers: null });
    const { user } = mount();
    await fill(user);
    await settle();
    expect(previewOutcome).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: SAVE_LABELLED })).toBeNull();
    expect(previewWriteDisclosure).not.toHaveBeenCalled();
  });

  it("offers the same notice to every role that writes", async () => {
    vi.mocked(previewOutcome).mockResolvedValue(kept);
    await renderAsRoles(
      () => <AddMemoryDialog open onOpenChange={vi.fn()} identity={identity} onAdded={vi.fn()} />,
      ["writer", "admin", "org_admin"],
      async (_role, view) => {
        await fill(userEvent.setup());
        expect(await view.findByRole("button", { name: SAVE_LABELLED })).toBeInTheDocument();
      },
    );
  });
});
