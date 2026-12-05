import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MemoryDetail, type MyNamespaceEntry, type WhoAmI } from "../../api";
import {
  assignStewardship,
  getStewardship,
  listStewardship,
  type StewardshipItem,
  type StewardshipList,
} from "../../api/stewardship";
import { MemoryInspector } from "../../components/MemoryInspector";
import { StewardshipDialog } from "../../flows/StewardshipDialog";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { assignRefusal, PROBLEM_LABEL, STATE_LABEL } from "../../lib/stewardship";
import { axeViolations } from "../../test/axe";
import { generatedOpsText } from "../../test/opNames";
import { StewardshipPanel } from "./Stewardship";

vi.mock("../../api/stewardship", () => ({
  listStewardship: vi.fn(),
  getStewardship: vi.fn(),
  assignStewardship: vi.fn(),
}));
// The dialog's suggestions, and the reads the memory drawer makes when it opens.
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listGrants: vi.fn(async () => ({ rows: [] })),
  listMine: vi.fn(async () => []),
  getMemory: vi.fn(),
  memoryHistory: vi.fn(async () => ({ rows: [] })),
  memoryRelated: vi.fn(async () => ({ results: [] })),
  memoryLineage: vi.fn(async () => ({ steps: [] })),
  getProvenance: vi.fn(async () => ({ found: false })),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
}));
vi.mock("../../api/memoryLifecycle", () => ({
  memoryEvidence: vi.fn(async () => ({ found: true, truncated: false, items: [] })),
  memoryBacklinks: vi.fn(async () => ({ found: true, digests: [], links_in: [], links_out: [] })),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const identity = { org: "acme", namespace: "team", agent: "loom-ui" };
const SCOPE = { org: "acme", namespace: "team" };
const NEEDS_ADMIN = "Needs admin on team. An admin of it can grant that.";
const ABSENT = "Stewardship is not available on this deployment yet.";

/** The signed-in person's role on the namespace the panel reads. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({ identity, whoami: person, myNamespaces: [member(role)], inspectedMemoryKey: null });
  });
}

const item = (key: string, over: Partial<StewardshipItem> = {}): StewardshipItem => ({
  target_kind: "memory",
  target_key: key,
  agent: "-",
  steward: "ana@example.com",
  responsible: "ana@example.com",
  review_every_days: 90,
  state: "never_reviewed",
  problem: null,
  ...over,
});

/** A namespace as the server lists it: items with a problem first. */
const LIST: StewardshipList = {
  items: [
    item("sla-hours", { steward: "", responsible: "lead@example.com", problem: "unassigned" }),
    item("on-call-rota", { steward: "group:ops", responsible: "lead@example.com", agent: "support" }),
    item("old-runbook", { state: "missing" }),
    item("refund-window"),
  ],
  truncated: false,
  counts: { total: 4, by_state: { never_reviewed: 3, missing: 1 }, by_problem: { unassigned: 1 } },
  fallback_steward: "lead@example.com",
  fallback_problem: null,
};

const refused = (message: string, status = 422, code = "VALIDATION_FAILED") => new ApiError({ status, code, message });

const dialog = (onClose: () => void = () => {}) =>
  render(
    <StewardshipDialog
      org="acme"
      namespace="team"
      target={{ kind: "memory", key: "refund-window", agent: "-" }}
      onClose={onClose}
    />,
  );

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(listStewardship).mockReset();
  vi.mocked(getStewardship).mockReset();
  vi.mocked(assignStewardship).mockReset();
  vi.mocked(listStewardship).mockResolvedValue(LIST);
  vi.mocked(assignStewardship).mockResolvedValue({ changed: true });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
});

describe("the Stewardship tab", () => {
  // Fails when the tab draws from anything but its own read, or drops a column of it.
  it("reads on open", async () => {
    seed("admin");
    const { container } = render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(listStewardship).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listStewardship).mock.calls[0][0]).toEqual(SCOPE);
    expect(vi.mocked(listStewardship).mock.calls[0][1]).toMatchObject({ mine: false, problemsOnly: false, limit: 500 });
    // The counts cover the namespace, whatever is listed.
    expect(
      screen.getByText(
        "In this namespace: 4 items under stewardship. No review recorded 3 · Item unavailable 1 · No steward 1",
      ),
    ).toBeVisible();
    expect(screen.getByText("Fallback steward: lead@example.com")).toBeVisible();
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(4);
    // No steward: the problem, and who it falls to.
    expect(within(rows[0]).getByText("No steward")).toBeVisible();
    expect(within(rows[0]).getByText("falls to lead@example.com")).toBeVisible();
    // A group by its id, and the agent when the row has one.
    expect(within(rows[1]).getByText("group ops")).toBeVisible();
    expect(within(rows[1]).getByText("support")).toBeVisible();
    // A missing item says so in place of a state.
    expect(within(rows[2]).getByText("Item unavailable")).toBeVisible();
    expect(within(rows[2]).queryByText("No review recorded")).toBeNull();
    expect(within(rows[3]).getByText("No review recorded")).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when the server gains a state or a problem the dashboard shows as a raw code.
  it("every state and problem the server sends has one label", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    const values = (field: string) => {
      const line = new RegExp(`export interface StewardshipItem \\{[^}]*?\\n  ${field}\\?: ([^;]+);`).exec(text);
      return [...(line?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    };
    expect(Object.keys(STATE_LABEL).sort()).toEqual(values("state").sort());
    expect(Object.keys(PROBLEM_LABEL).sort()).toEqual(values("problem").sort());
    expect(values("state").length).toBeGreaterThan(0);
    const labels = [...Object.values(STATE_LABEL), ...Object.values(PROBLEM_LABEL)];
    expect(new Set(labels).size).toBe(labels.length);
  });

  // Fails when a role below admin loses the rows, or is offered a write the server refuses.
  it("a viewer sees the rows and what each control needs", async () => {
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(within(table).getAllByRole("row")).toHaveLength(5);
    const change = screen.getByRole("button", { name: "Change" });
    expect(change).toHaveAttribute("aria-disabled", "true");
    expect(change).toHaveAccessibleDescription(NEEDS_ADMIN);
    await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    const menu = await screen.findByRole("menu", { name: "Actions for refund-window" });
    for (const name of ["Change steward…", "Remove steward", "End stewardship"]) {
      const entry = within(menu).getByRole("menuitem", { name });
      expect(entry).toHaveAttribute("aria-disabled", "true");
      expect(entry).toHaveAccessibleDescription(NEEDS_ADMIN);
      await userEvent.click(entry);
    }
    expect(assignStewardship).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Fails when a filter runs in the browser over the listed rows instead of on the server.
  it("sends Mine and Problems only to the server, and says when nothing matches", async () => {
    seed("writer");
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    vi.mocked(listStewardship).mockResolvedValue({ ...LIST, items: [] });
    const mine = screen.getByRole("button", { name: "Mine" });
    expect(mine).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(mine);
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    expect(vi.mocked(listStewardship).mock.calls[1][1]).toMatchObject({ mine: true, problemsOnly: false });
    expect(mine).toHaveAttribute("aria-pressed", "true");
    // Items exist, none match: not the empty state.
    expect(await screen.findByRole("button", { name: "Clear filters" })).toBeVisible();
    expect(screen.queryByText("No stewards yet")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Problems only" }));
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(3));
    expect(vi.mocked(listStewardship).mock.calls[2][1]).toMatchObject({ mine: true, problemsOnly: true });
  });

  // Fails when a row action writes another target, or ends stewardship without asking.
  it("an admin removes a steward and ends stewardship from the row's menu", async () => {
    seed("admin");
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    const pick = async (name: string) => {
      await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
      await userEvent.click(await screen.findByRole("menuitem", { name }));
    };
    const target = { kind: "memory", key: "refund-window", agent: "-" };
    await pick("Remove steward");
    await waitFor(() => expect(assignStewardship).toHaveBeenCalledWith(SCOPE, target, { steward: "" }));
    // The list is read again after the write.
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    await pick("End stewardship");
    // The steward goes with the interval, as the confirmation says.
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenLastCalledWith(SCOPE, target, { steward: "", review_every_days: 0 }),
    );
    // An item with nobody named has no steward to remove.
    await userEvent.click(screen.getByRole("button", { name: "Actions for sla-hours" }));
    expect(await screen.findByRole("menuitem", { name: "End stewardship" })).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: "Remove steward" })).toBeNull();
  });

  // Fails when the fallback steward's form asks for an interval, which the server refuses
  // for the namespace, or addresses a memory.
  it("an admin names the fallback steward, with no interval", async () => {
    vi.mocked(getStewardship).mockResolvedValue({
      found: true,
      item: { target_kind: "namespace", target_key: "", steward: "lead@example.com", review_every_days: 0 },
    });
    seed("admin");
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    const box = await screen.findByRole("dialog", { name: "Fallback steward" });
    const steward = await within(box).findByRole("combobox", { name: "Steward" });
    expect(steward).toHaveValue("lead@example.com");
    expect(vi.mocked(getStewardship).mock.calls[0].slice(0, 2)).toEqual([SCOPE, { kind: "namespace" }]);
    expect(within(box).queryByRole("spinbutton")).toBeNull();
    await userEvent.clear(steward);
    await userEvent.type(steward, "ana@example.com");
    await userEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, { kind: "namespace" }, { steward: "ana@example.com" }),
    );
    // The register is read again after the write.
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Fallback steward" })).toBeNull());
  });

  // Fails when a write made from the memory drawer over the tab leaves the register as it
  // was read before the write.
  it("reads again after a write from the memory drawer", async () => {
    vi.mocked(listStewardship).mockResolvedValueOnce({ items: [], counts: { total: 0 }, fallback_steward: "" });
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByText("No stewards yet")).toBeVisible();
    // The app's drawer reports each of its writes through the store.
    act(() => useStore.getState().bumpMemoriesVersion());
    expect(await screen.findByRole("table", { name: "Stewardship" })).toBeVisible();
    expect(listStewardship).toHaveBeenCalledTimes(2);
  });

  // Fails when an empty namespace reads as an error, or tells a reader to do an admin's step.
  it("says No stewards yet, with the admin's next step", async () => {
    vi.mocked(listStewardship).mockResolvedValue({ items: [], counts: { total: 0 }, fallback_steward: "" });
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByText("No stewards yet")).toBeVisible();
    expect(screen.getByText(/open a memory and choose Stewardship from its More menu/)).toBeVisible();
    expect(screen.getByText("Fallback steward: none")).toBeVisible();
    cleanup();
    resetNamespaceRoleCache();
    seed("viewer");
    render(<StewardshipPanel />);
    expect(await screen.findByText("A namespace admin names a steward for a shared memory.")).toBeVisible();
  });

  // Fails when a build without the op shows an error banner, or a real failure shows no Retry.
  it("says stewardship is not available when the server lacks the op", async () => {
    vi.mocked(listStewardship).mockRejectedValue(new ApiError({ status: 404, message: "Not Found" }));
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByText(ABSENT)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Change" })).toBeNull();
    cleanup();
    // Any other failure keeps the error state.
    vi.mocked(listStewardship).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    resetNamespaceRoleCache();
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();
    expect(screen.queryByText(ABSENT)).toBeNull();
  });

  // Fails when a role that cannot list is sent the read.
  it("reads nothing for a role it does not know", async () => {
    act(() => {
      useStore.setState({ identity, whoami: person, myNamespaces: null, inspectedMemoryKey: null });
    });
    render(<StewardshipPanel />);
    expect(await screen.findByText("Your role on this namespace is still loading.")).toBeVisible();
    expect(listStewardship).not.toHaveBeenCalled();
  });
});

describe("the stewardship item dialog", () => {
  const SHARED: MemoryDetail = {
    found: true,
    memory_id: "m-1",
    value: "Refunds within 30 days",
    memory_type: "semantic",
    confidence: 0.9,
    version: 2,
    pinned: false,
    created_at: "2026-09-18T09:00:00Z",
    updated_at: "2026-09-18T09:00:00Z",
    tags: [],
    status: "active",
    agent: "support",
    user_id: "-",
    session_id: "-",
  };
  const inspector = (memoryKey: string, onChanged = () => {}) => (
    <MemoryInspector identity={identity} memoryKey={memoryKey} onClose={() => {}} onChanged={onChanged} />
  );
  /** The Stewardship entry of the More menu, once the drawer shows its memory. */
  const entry = async () => {
    await screen.findByText("Refunds within 30 days");
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    return within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", {
      name: "Stewardship…",
    });
  };
  const drawer = async (detail: MemoryDetail, onChanged?: () => void) => {
    vi.mocked(getMemory).mockResolvedValue(detail);
    render(inspector("refund-window", onChanged));
    return entry();
  };

  // Fails when the drawer's entry addresses another row than the one on screen, sends a
  // field the admin did not set, or saves without telling the page under the drawer.
  it("an admin assigns from the drawer", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    seed("admin");
    const changed = vi.fn();
    await userEvent.click(await drawer(SHARED, changed));
    const box = await screen.findByRole("dialog", { name: "Stewardship · refund-window" });
    expect(await within(box).findByText("No steward is assigned. A namespace admin can assign one.")).toBeVisible();
    const target = { kind: "memory", key: "refund-window", agent: "support" };
    expect(vi.mocked(getStewardship).mock.calls[0].slice(0, 2)).toEqual([SCOPE, target]);
    const steward = within(box).getByRole("combobox", { name: "Steward" });
    expect(steward).toHaveAccessibleDescription(/People with a writer or admin grant on this namespace/);
    await userEvent.type(steward, "ana@example.com");
    await userEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, target, {
        steward: "ana@example.com",
        review_every_days: 90,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Stewardship · refund-window" })).toBeNull());
    // The drawer's own report of a write: the lists under it read again.
    expect(changed).toHaveBeenCalledTimes(1);
  });

  // Fails when the dialog of the memory left opens again on the one the drawer moved to.
  it("the drawer closes the dialog when it moves to another memory", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    vi.mocked(getMemory).mockImplementation(async (_id, key) =>
      key === "refund-window" ? SHARED : { ...SHARED, memory_id: "m-2", value: "Paid within 14 days" },
    );
    seed("admin");
    const view = render(inspector("refund-window"));
    await userEvent.click(await entry());
    expect(await screen.findByRole("dialog", { name: "Stewardship · refund-window" })).toBeVisible();
    view.rerender(inspector("payout-window"));
    await screen.findByText("Paid within 14 days");
    expect(screen.queryByRole("dialog", { name: /^Stewardship · / })).toBeNull();
    expect(getStewardship).toHaveBeenCalledTimes(1);
  });

  // Fails when the entry opens for a row the server answers as not found, or refuses.
  it("the drawer's entry says why one user's row and a sensitive row take no steward", async () => {
    seed("admin");
    const owned = await drawer({ ...SHARED, user_id: "alice" });
    expect(owned).toHaveAttribute("aria-disabled", "true");
    expect(owned).toHaveAccessibleDescription(/belongs to one user or session/);
    cleanup();
    const sensitive = await drawer({ ...SHARED, sensitivity: "high" });
    expect(sensitive).toHaveAccessibleDescription("A sensitive memory takes no steward.");
    await userEvent.click(sensitive);
    expect(getStewardship).not.toHaveBeenCalled();
  });

  // Fails when a refused steward or interval is said in a toast or over the form, where the
  // field it is about does not carry it.
  it("a 422 shows beside its field", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: true, item: item("refund-window") });
    seed("admin");
    dialog();
    const steward = await screen.findByRole("combobox", { name: "Steward" });
    expect(steward).toHaveValue("ana@example.com");
    expect(steward).not.toHaveAttribute("aria-invalid");
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      refused("bob@example.com holds no writer or admin grant on team; grant one with grants.create, or name a group"),
    );
    await userEvent.clear(steward);
    await userEvent.type(steward, "bob@example.com");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const said =
      "bob@example.com holds no writer or admin grant on this namespace. Grant one under Members, or name a group.";
    expect(await screen.findByText(said)).toBeVisible();
    expect(steward).toHaveAttribute("aria-invalid", "true");
    expect(steward).toHaveAccessibleDescription(new RegExp(`^${said}`));
    // Only the changed field was sent.
    expect(assignStewardship).toHaveBeenCalledWith(SCOPE, expect.anything(), { steward: "bob@example.com" });
    // The interval's refusal goes beside the interval, and typing clears the steward's.
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      refused("review_every_days: 30 to 730 days, or 0 to end stewardship"),
    );
    await userEvent.type(steward, "x");
    expect(steward).not.toHaveAttribute("aria-invalid");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const days = screen.getByRole("spinbutton", { name: "Review every (days)" });
    await waitFor(() => expect(days).toHaveAttribute("aria-invalid", "true"));
    expect(days).toHaveAccessibleDescription(/^30 to 730 days, or 0 to end stewardship\./);
    // A number the server would refuse is not sent.
    await userEvent.clear(days);
    await userEvent.type(days, "12");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(days).toHaveAccessibleDescription(/^Enter a whole number from 30 to 730\./);
    expect(assignStewardship).toHaveBeenCalledTimes(2);
  });

  // Fails when a refusal about neither field is dropped, put beside a field, or closes the
  // form it answers.
  it("a memory that is no longer live is said over the form", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      refused("no live memory refund-window in team", 404, "RESOURCE_NOT_FOUND"),
    );
    seed("admin");
    // The dialog is open for as long as its caller renders it: closing is this call.
    const closed = vi.fn();
    dialog(closed);
    const steward = await screen.findByRole("combobox", { name: "Steward" });
    await userEvent.type(steward, "ana@example.com");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This memory is not live any more, so it takes no steward. It may have been deleted, renamed or replaced.",
    );
    expect(steward).not.toHaveAttribute("aria-invalid");
    expect(screen.getByRole("spinbutton", { name: "Review every (days)" })).not.toHaveAttribute("aria-invalid");
    expect(closed).not.toHaveBeenCalled();
  });

  // Fails when a refusal the server can answer reaches the reader as a raw code, names an
  // operation, or lands on the wrong field.
  it("words every refusal of an assignment", () => {
    const at = (message: string, status = 422, code = "VALIDATION_FAILED") =>
      assignRefusal(refused(message, status, code));
    for (const message of [
      "bob@example.com cannot sign in; name another steward",
      "a steward is a Loom account or a group; agent:bot is neither",
      "group ops is not a live group with a member",
      "steward: the fallback steward is a person, not a group",
      "bob@example.com holds no writer or admin grant on team; grant one with grants.create, or name a group",
    ])
      expect(at(message).field, message).toBe("steward");
    expect(at("bob@example.com cannot sign in; name another steward").text).toBe(
      "bob@example.com cannot sign in. Name another steward.",
    );
    expect(at("group ops is not a live group with a member").text).toBe("Group ops is not a live group with a member.");
    // The fallback steward is a person: its line suggests no group.
    const ungranted = refused("bob@example.com holds no writer or admin grant on team; grant one with grants.create");
    expect(assignRefusal(ungranted, false).text).toBe(
      "bob@example.com holds no writer or admin grant on this namespace. Grant one under Members.",
    );
    expect(at("review_every_days: an item not under stewardship needs an interval of 30 days or more")).toEqual({
      field: "interval",
      text: "An item not under stewardship needs an interval of 30 days or more.",
    });
    // What is about neither field goes over the form, in the server's words.
    for (const message of [
      "a sensitive memory takes no steward",
      "a memory over 16384 bytes takes no steward; store it as a document",
      "team has 500 items under stewardship; end one first",
    ]) {
      expect(at(message).field, message).toBeNull();
      expect(at(message).text, message).toContain(message);
    }
    // A memory that is gone is not a deployment without stewardship, though both answer 404.
    expect(at("no live memory refund-window in team", 404, "RESOURCE_NOT_FOUND").text).toMatch(/not live any more/);
    expect(at("Not Found", 404, "").text).toBe(ABSENT);
    expect(at("not every replica records stewardship; retry after the rollout", 503, "OVERLOADED").field).toBeNull();
  });

  // Fails when a reader below admin is shown fields the server would refuse, or two Closes.
  it("a memory with no steward says who can assign one", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    seed("viewer");
    const { baseElement } = dialog();
    expect(await screen.findByText("No steward is assigned. A namespace admin can assign one.")).toBeVisible();
    expect(screen.getByText(NEEDS_ADMIN)).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Steward" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.getByRole("button", { name: "Close" })).toBeVisible();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when the dialog shows an error banner in front of a build without the op.
  it("says stewardship is not available when its read finds no op", async () => {
    vi.mocked(getStewardship).mockRejectedValue(new ApiError({ status: 404, message: "Not Found" }));
    seed("admin");
    dialog();
    expect(await screen.findByText(ABSENT)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });
});
