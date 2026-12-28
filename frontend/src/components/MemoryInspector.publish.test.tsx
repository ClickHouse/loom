// "Publish to <namespace>…" in the memory drawer's More menu: offered from the row's own label
// view, never from whoami, naming the target the server bound as fixed text, and confirming
// the preview the server filled.
import { cleanup, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MemoryDetail, type WhoAmI } from "../api";
import { confirmDisclosure, previewDisclosure, type DisclosurePreview, type LabelView } from "../api/labels";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { renderAsRoles, ROLE_NAMESPACE } from "../test/renderAsRoles";
import { render } from "../test/rtl";
import { MemoryInspector } from "./MemoryInspector";
// Loaded with the file: the menu imports the dialog on its first press, and a test's time
// bound is not for that first load.
import "./PublishDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../api/labels", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/labels")>()),
  previewDisclosure: vi.fn(),
  confirmDisclosure: vi.fn(),
}));

const ID = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192";
const ITEM = "knowledge:acl-0123456789abcdef01234567/https://docs.example.com/plan#a";
const SHA = "e".repeat(64);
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
    created_at: "2026-03-01T10:00:00Z",
    updated_at: "2026-03-01T10:00:00Z",
    label: l,
  }) as MemoryDetail;
const who = (declassifies: boolean): WhoAmI => ({
  authenticated: true,
  subject: "ada@example.com",
  org: "dev",
  roles: ["USER"],
  declassifies,
});
const identity = { org: "dev", namespace: ROLE_NAMESPACE, agent: "loom-ui" };
const preview: DisclosurePreview = {
  items: [ITEM],
  item_count: 1,
  target_readers: 12,
  newly_reading: 4,
  readers_over: null,
  preview_sha256: SHA,
};

function drawer() {
  return <MemoryInspector identity={identity} memoryKey="launch_plan" onClose={() => {}} onChanged={() => {}} />;
}

async function menuItems(): Promise<string[]> {
  await screen.findByText("The launch moves to May.");
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
  const menu = await screen.findByRole("menu", { name: "More actions" });
  return within(menu)
    .getAllByRole("menuitem")
    .map((i) => i.textContent ?? "");
}

describe("Publish in the memory drawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    invalidateShared();
    sessionStorage.clear();
  });
  afterEach(() => cleanup());

  // Fails when the action reads whoami instead of the row's own facts.
  it("shows Publish from can_disclose, whatever whoami.declassifies says", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_disclose: true, disclosure_target: "eng" })));
    useStore.setState({ authed: true, whoami: who(false), identity });
    render(drawer());
    expect(await menuItems()).toContain("Publish to eng…");
    cleanup();

    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_disclose: false })));
    useStore.setState({ authed: true, whoami: who(true), identity });
    render(drawer());
    expect((await menuItems()).some((n) => n.startsWith("Publish"))).toBe(false);
  });

  // Fails when the dialog offers a target picker, sends another target than the label's, or
  // shows counts of its own instead of the server's preview.
  it("names the bound target, shows the preview's counts and confirms with its hash", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_disclose: true, disclosure_target: "eng" })));
    vi.mocked(previewDisclosure).mockResolvedValue(preview);
    vi.mocked(confirmDisclosure).mockResolvedValue(true);
    useStore.setState({ authed: true, whoami: who(false), identity });
    render(drawer());
    await menuItems();
    await userEvent.click(screen.getByRole("menuitem", { name: "Publish to eng…" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish to eng" });
    expect(
      await within(dialog).findByText("12 people read eng; 4 of them will read it for the first time."),
    ).toBeVisible();
    expect(within(dialog).getByText(ITEM)).toBeVisible();
    expect(within(dialog).queryByRole("combobox")).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Publish to eng" }));
    await vi.waitFor(() => expect(confirmDisclosure).toHaveBeenCalledTimes(1));
    expect(previewDisclosure).toHaveBeenCalledWith("dev", ID, "eng");
    expect(confirmDisclosure).toHaveBeenCalledWith("dev", ID, "eng", preview);
  });

  // Fails when a target too wide to count shows a number.
  it("says the readers are too many to count past the server's bound", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_disclose: true, disclosure_target: "eng" })));
    vi.mocked(previewDisclosure).mockResolvedValue({
      ...preview,
      target_readers: null,
      newly_reading: null,
      readers_over: 5000,
    });
    useStore.setState({ authed: true, whoami: who(false), identity });
    render(drawer());
    await menuItems();
    await userEvent.click(screen.getByRole("menuitem", { name: "Publish to eng…" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish to eng" });
    expect(
      await within(dialog).findByText("Too many readers of eng to count; every one of them will read it."),
    ).toBeVisible();
  });

  // Fails when a row whose label keeps namespaces is said to reach every reader of the target.
  it("names the namespaces a reader must also read when the label keeps them", async () => {
    vi.mocked(getMemory).mockResolvedValue(
      memory(label({ namespaces: ["finance"], can_disclose: true, disclosure_target: "eng" })),
    );
    vi.mocked(previewDisclosure).mockResolvedValue(preview);
    useStore.setState({ authed: true, whoami: who(false), identity });
    render(drawer());
    await menuItems();
    await userEvent.click(screen.getByRole("menuitem", { name: "Publish to eng…" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish to eng" });
    expect(
      await within(dialog).findByText("12 people read eng; up to 4 of them will read it for the first time."),
    ).toBeVisible();
    expect(within(dialog).getByText(/who also read finance will read this memory/)).toBeVisible();
    expect(within(dialog).queryByText(/Every reader/)).toBeNull();
  });

  // The action follows the row, not the role: each role sees it exactly when the row offers it.
  it("offers Publish to every role whose row's view says so", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory(label({ can_disclose: true, disclosure_target: "eng" })));
    await renderAsRoles(drawer, ["viewer", "writer", "admin"], async () => {
      expect(await menuItems()).toContain("Publish to eng…");
    });
  });
});
