import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MemoryMoveResult, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { MemoryInspector } from "./MemoryInspector";

// The inspector renames a key through `memory.move` — a dry run first, shown as a
// preview, then the real move, which toasts and re-reads the row. A `status='duplicate'`
// row whose payload carries `canonical_key` wears a "redirects to <key>" badge.

const LIVE: MemoryDetail = {
  found: true,
  value: "oat milk, no sugar",
  memory_type: "preference",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: ["coffee"],
  status: "active",
  agent: "claude-desktop",
};

const REDIRECTED: MemoryDetail = {
  ...LIVE,
  status: "duplicate",
  canonical_key: "prefs/coffee",
  duplicate_of: "m-2",
};

const ORIGINAL = {
  found: true,
  memory_id: "m-2",
  namespace: "team-alerts",
  memory_key: "prefs/coffee",
  agent: "cafe",
  user_id: "lee",
  session_id: "s-9",
  value: "dark roast",
  version: 1,
  pinned: false,
  created_at: null,
};

const MOVED: MemoryMoveResult = {
  from_key: "coffee_pref",
  to_key: "prefs/coffee",
  redirected: true,
  memory_id: "m-2",
  version: 4,
  content_sha256: "abc",
  advisories: [],
  dry_run: false,
  memory_type: "",
  value_preview: "",
};

// The toast store has no viewport in this render; assert the call.
vi.mock("../lib/errorWords", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/errorWords")>()),
  toastCommitted: vi.fn(),
}));
vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true), ConfirmViewport: () => null }));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => LIVE),
    getMemoryById: vi.fn(),
    setMemory: vi.fn(),
    deleteMemory: vi.fn(),
    pinMemory: vi.fn(),
    moveMemory: vi.fn(
      async (_id: unknown, fromKey: string, toKey: string, opts: { dryRun?: boolean; keepRedirect?: boolean } = {}) =>
        opts.dryRun
          ? {
              ...MOVED,
              from_key: fromKey,
              to_key: toKey,
              redirected: false,
              memory_id: "",
              version: 0,
              content_sha256: "",
              dry_run: true,
              memory_type: "preference",
              value_preview: "oat milk, no sugar",
            }
          : { ...MOVED, from_key: fromKey, to_key: toKey, redirected: opts.keepRedirect !== false },
    ),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { deleteMemory, getMemory, getMemoryById, moveMemory, pinMemory, setMemory } from "../api";
import { ApiError } from "../lib/errors";
import { toast, toastError } from "./Toast";
import { toastCommitted } from "../lib/errorWords";

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team-alerts"],
};
const identity = { org: "dev", namespace: "team-alerts", agent: "loom-ui" };

const PENDING = new ApiError({ status: 503, code: "PUBLICATION_PENDING", detail: { retryable: false } });

function seed(role: MyNamespaceEntry["role"]) {
  useStore.setState({
    authed: true,
    whoami: person,
    myNamespaces: [row("team-alerts", role)],
    identity,
    inspectedMemoryKey: "coffee_pref",
  });
}

async function open(onChanged = () => {}) {
  render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={onChanged} />);
  await waitFor(() => expect(getMemory).toHaveBeenCalled());
  await screen.findByText("oat milk, no sugar");
}

/** Rename lives in the footer's More menu. */
async function openRename() {
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
}

describe("MemoryInspector rename with redirect", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(LIVE);
    vi.mocked(getMemoryById).mockResolvedValue(ORIGINAL);
  });
  afterEach(() => {
    cleanup();
    useStore.setState({
      whoami: null,
      myNamespaces: null,
      identity: null,
      inspectedMemoryKey: null,
      inspectedOwner: null,
      inspectedAgent: "",
      inspectedScope: null,
    });
  });

  it("previews with dry_run first, then moves for real, toasts and re-reads the row", async () => {
    seed("writer");
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, user_id: "ada", session_id: "s-7" });
    const onChanged = vi.fn();
    await open(onChanged);

    expect(screen.queryByTestId("rename-form")).toBeNull();
    await openRename();
    const form = screen.getByTestId("rename-form");

    const input = within(form).getByLabelText("New key");
    expect(input).toHaveValue("coffee_pref");
    expect(within(form).getByRole("checkbox", { name: "Keep old key readable (redirect)" })).toBeChecked();
    // The prefilled key is the current one — nothing to move yet.
    expect(within(form).getByRole("button", { name: "Preview" })).toBeDisabled();
    expect(within(form).getByRole("button", { name: "Rename" })).toBeDisabled();

    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    await userEvent.click(within(form).getByRole("button", { name: "Preview" }));

    await waitFor(() => expect(moveMemory).toHaveBeenCalledTimes(1));
    // The row's own identity, not the inspector's (loom-ui here; `*` when opened from a list).
    expect(vi.mocked(moveMemory).mock.calls[0][0]).toEqual({
      org: "dev",
      namespace: "team-alerts",
      agent: "claude-desktop",
      user_id: "ada",
      session_id: "s-7",
    });
    expect(vi.mocked(moveMemory).mock.calls[0].slice(1)).toEqual([
      "coffee_pref",
      "prefs/coffee",
      { keepRedirect: true, dryRun: true },
    ]);
    const preview = await screen.findByTestId("rename-preview");
    expect(preview).toHaveTextContent(
      "Would write prefs/coffee as preference and leave coffee_pref redirecting to it.",
    );
    expect(preview).toHaveTextContent("oat milk, no sugar");

    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(moveMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(moveMemory).mock.calls[1].slice(1)).toEqual([
      "coffee_pref",
      "prefs/coffee",
      { keepRedirect: true, dryRun: false },
    ]);
    // The form closes, the list is told, the row is re-read and now wears the badge.
    await waitFor(() => expect(screen.queryByTestId("rename-form")).toBeNull());
    expect(onChanged).toHaveBeenCalled();
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(2));
    const badge = await screen.findByTestId("redirect-badge");
    expect(badge).toHaveTextContent("Open original");
    const target = screen.getByRole("region", { name: "Original memory" });
    expect(within(target).getByText("prefs/coffee")).toBeVisible();
    expect(within(target).getByText("ID m-2")).toBeVisible();
    expect(toast).toHaveBeenCalledWith("Renamed to prefs/coffee — the old key redirects to it", "ok");
  });

  it("keeps the form open when the new key is written but the old one is not moved yet", async () => {
    seed("writer");
    const onChanged = vi.fn();
    await open(onChanged);
    await openRename();
    const form = screen.getByTestId("rename-form");
    const input = within(form).getByLabelText("New key");
    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    vi.mocked(moveMemory).mockRejectedValueOnce(PENDING);
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await waitFor(() =>
      expect(toastCommitted).toHaveBeenCalledWith(
        PENDING,
        "prefs/coffee is written, but coffee_pref is not moved yet. Rename again to finish the move.",
      ),
    );
    // A second Rename finishes the move: the form is still there to send it, and holds the
    // key and the redirect, since another key would leave the first one behind.
    expect(screen.getByTestId("rename-form")).toBeInTheDocument();
    expect(within(form).getByLabelText("New key")).toHaveAttribute("readonly");
    expect(within(form).getByRole("checkbox", { name: "Keep old key readable (redirect)" })).toBeDisabled();
    expect(onChanged).not.toHaveBeenCalled();
    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(screen.queryByTestId("rename-form")).toBeNull());
    expect(vi.mocked(moveMemory).mock.calls.at(-1)?.slice(1, 3)).toEqual(["coffee_pref", "prefs/coffee"]);
    expect(onChanged).toHaveBeenCalled();
  });

  it("closes the editor on a saved value whose search copy lags, and reads the row again", async () => {
    seed("writer");
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const value = screen.getByLabelText("Memory value");
    await userEvent.clear(value);
    await userEvent.type(value, "black");
    vi.mocked(setMemory).mockRejectedValueOnce(PENDING);
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, value: "black" });
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(screen.queryByLabelText("Memory value")).toBeNull());
    expect(await screen.findByText("black")).toBeInTheDocument();
    expect(setMemory).toHaveBeenCalledTimes(1);
  });

  it("refuses to save unparseable text over an object value", async () => {
    seed("writer");
    const stored = { term: "ARR", body: "Annual recurring revenue." };
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, memory_type: "definition", value: stored });
    render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const value = screen.getByLabelText("Memory value");
    // The closing brace is lost: saved as it is, the text would replace the object with a string.
    await userEvent.clear(value);
    await userEvent.click(value);
    await userEvent.paste('{"term": "ARR", "body": "Yearly recurring revenue."');
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    expect(value).toHaveAccessibleDescription(
      "This memory holds an object and the text is not valid JSON, so it was not saved. Correct it, or cancel to keep the stored value.",
    );
    expect(value).toHaveAttribute("aria-invalid", "true");
    expect(setMemory).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Memory value")).toBe(value);
    // The error leaves with the next keystroke, and the corrected text is saved as an object.
    await userEvent.type(value, "}");
    expect(value).not.toHaveAttribute("aria-invalid");
    vi.mocked(setMemory).mockResolvedValueOnce({ version: 4, pinned: false });
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0][2]).toEqual({ term: "ARR", body: "Yearly recurring revenue." });
  });

  it("saves text that is no JSON over a stored text, as it is", async () => {
    seed("writer");
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const value = screen.getByLabelText("Memory value");
    await userEvent.clear(value);
    await userEvent.click(value);
    await userEvent.paste('{"milk": "oat"');
    vi.mocked(setMemory).mockResolvedValueOnce({ version: 4, pinned: false });
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0][2]).toBe('{"milk": "oat"');
  });

  it("holds the redirect on a no_delete row, which a rename without one would delete", async () => {
    seed("writer");
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, lock_mode: "no_delete" });
    await open();
    await openRename();
    const form = screen.getByTestId("rename-form");
    const redirect = within(form).getByRole("checkbox", { name: "Keep old key readable (redirect)" });
    expect(redirect).toBeChecked();
    expect(redirect).toBeDisabled();
    const input = within(form).getByLabelText("New key");
    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(moveMemory).toHaveBeenCalled());
    expect(vi.mocked(moveMemory).mock.calls[0][3]).toEqual({ keepRedirect: true, dryRun: false });
  });

  it("a rename that answers after the drawer moved leaves the new key's drawer, and says where the old key went", async () => {
    seed("writer");
    let finish: (r: MemoryMoveResult) => void = () => {};
    vi.mocked(moveMemory).mockImplementationOnce(() => new Promise((r) => (finish = r)));
    const view = render(
      <MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={() => {}} />,
    );
    await screen.findByText("oat milk, no sugar");
    await openRename();
    const form = screen.getByTestId("rename-form");
    const input = within(form).getByLabelText("New key");
    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, value: "black" });
    view.rerender(
      <MemoryInspector identity={identity} memoryKey="morning_routine" onClose={() => {}} onChanged={() => {}} />,
    );
    await screen.findByText("black");
    await act(async () => finish({ ...MOVED, redirected: false }));
    // The late move cannot replace the newly opened memory.
    expect(screen.getByText("black")).toBeInTheDocument();
    expect(useStore.getState().inspectedMemoryKey).toBe("coffee_pref");
    expect(toast).toHaveBeenCalledWith("Renamed coffee_pref to prefs/coffee — the old key was deleted", "ok");
  });

  it("a rename cancelled while it runs reads the key again when it answers, under a new Edit", async () => {
    seed("writer");
    let finish: (r: MemoryMoveResult) => void = () => {};
    vi.mocked(moveMemory).mockImplementationOnce(() => new Promise((r) => (finish = r)));
    const onClose = vi.fn();
    render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={onClose} onChanged={() => {}} />);
    await screen.findByText("oat milk, no sugar");
    await openRename();
    const form = screen.getByTestId("rename-form");
    const input = within(form).getByLabelText("New key");
    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await userEvent.click(within(form).getByRole("button", { name: "Cancel" }));
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    vi.mocked(getMemory).mockResolvedValue({ found: false } as never);
    await act(async () => finish({ ...MOVED, redirected: false }));
    // The key was deleted: the drawer reads it again and shows it gone, with no form left
    // open behind it, so one Escape closes the drawer.
    expect(await screen.findByText(/not found/i)).toBeInTheDocument();
    expect(toast).toHaveBeenCalledWith("Renamed coffee_pref to prefs/coffee — the old key was deleted", "ok");
    // No key writes the deleted key back.
    await userEvent.keyboard("edp{Meta>}{Enter}{/Meta}");
    expect(setMemory).not.toHaveBeenCalled();
    expect(deleteMemory).not.toHaveBeenCalled();
    expect(pinMemory).not.toHaveBeenCalled();
    await userEvent.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalled();
  });

  it("unticking the redirect sends keep_redirect false and follows the new key", async () => {
    seed("admin");
    await open();
    await openRename();
    const form = screen.getByTestId("rename-form");
    await userEvent.click(within(form).getByRole("checkbox", { name: "Keep old key readable (redirect)" }));
    expect(form).toHaveTextContent("The old key is deleted");
    const input = within(form).getByLabelText("New key");
    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(moveMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(moveMemory).mock.calls[0][3]).toEqual({ keepRedirect: false, dryRun: false });
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("prefs/coffee"));
    expect(useStore.getState()).toMatchObject({
      inspectedAgent: LIVE.agent,
      inspectedScope: { memoryId: MOVED.memory_id, exact: true, namespace: identity.namespace },
    });
  });

  it.each([LIVE.agent, ""])("opens a rename without a redirect in Graph under writer %j", async (agent) => {
    seed("admin");
    const onInspectMemory = vi.fn();
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, agent, user_id: "ada", session_id: "s-7" });
    render(
      <MemoryInspector
        identity={{ ...identity, agent: "*" }}
        memoryKey="coffee_pref"
        onInspectMemory={onInspectMemory}
        onClose={() => {}}
        onChanged={() => {}}
      />,
    );
    await screen.findByText("oat milk, no sugar");
    await openRename();
    const form = screen.getByTestId("rename-form");
    await userEvent.click(within(form).getByRole("checkbox", { name: "Keep old key readable (redirect)" }));
    const input = within(form).getByLabelText("New key");
    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await waitFor(() =>
      expect(onInspectMemory).toHaveBeenCalledWith(MOVED.to_key, {
        identity: { ...identity, agent, user_id: "ada", session_id: "s-7" },
        memoryId: MOVED.memory_id,
      }),
    );
    expect(vi.mocked(moveMemory).mock.calls[0][0]).toMatchObject({ agent, user_id: "ada", session_id: "s-7" });
    expect(useStore.getState().inspectedMemoryKey).toBe("coffee_pref");
  });

  it("opens the original by ID under its own writer, even when the dashboard has the same key", async () => {
    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    seed("viewer");
    await open();
    const badge = screen.getByTestId("redirect-badge");
    expect(badge).toHaveTextContent("Open original");
    const target = screen.getByRole("region", { name: "Original memory" });
    expect(within(target).getByText("prefs/coffee")).toBeVisible();
    expect(within(target).getByText("ID m-2")).toBeVisible();
    expect(badge).toHaveAccessibleName("Open original");
    expect(getMemoryById).not.toHaveBeenCalled();
    await userEvent.click(badge);
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("prefs/coffee"));
    expect(getMemoryById).toHaveBeenCalledWith("dev", "m-2", expect.objectContaining({ omit_high_value: true }));
    expect(useStore.getState()).toMatchObject({
      inspectedAgent: "cafe",
      inspectedOwner: { user_id: "lee", session_id: "s-9" },
      inspectedScope: { memoryId: "m-2", namespace: identity.namespace, exact: true },
    });
  });

  it.each([
    { found: false },
    { namespace: "elsewhere" },
    { memory_id: "other" },
    { memory_key: "other" },
    { agent: undefined },
  ])("keeps the copy open if the redirect target no longer matches %j", async (patch) => {
    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    vi.mocked(getMemoryById).mockResolvedValue({ ...ORIGINAL, ...patch });
    seed("viewer");
    await open();
    await userEvent.click(screen.getByTestId("redirect-badge"));
    expect(useStore.getState().inspectedMemoryKey).toBe("coffee_pref");
    expect(toast).toHaveBeenCalledWith(expect.stringContaining("verify the original"), "error");
  });

  it.each(["", "another"])("checks the listed writer %j on the copy's redirect", async (agent) => {
    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    seed("viewer");
    render(
      <MemoryInspector
        identity={identity}
        listedOriginal={{ memoryId: "m-2", memoryKey: "prefs/coffee", agent }}
        memoryKey="coffee_pref"
        onClose={() => {}}
        onChanged={() => {}}
      />,
    );
    await userEvent.click(await screen.findByTestId("redirect-badge"));
    expect(getMemoryById).toHaveBeenCalledWith("dev", "m-2", expect.objectContaining({ omit_high_value: true }));
    expect(useStore.getState().inspectedMemoryKey).toBe("coffee_pref");
    expect(toast).toHaveBeenCalledWith(expect.stringContaining("original"), "error");
  });

  it.each([
    { memoryId: "m-3", memoryKey: "prefs/coffee" },
    { memoryId: "m-2", memoryKey: "" },
  ])("disables a changed redirect in a listed copy (%j)", async (original) => {
    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    seed("viewer");
    render(
      <MemoryInspector
        identity={identity}
        listedOriginal={{ ...original, agent: "cafe" }}
        memoryKey="coffee_pref"
        onClose={() => {}}
        onChanged={() => {}}
      />,
    );
    expect(await screen.findByText(/link to the original changed/i)).toBeVisible();
    expect(screen.queryByTestId("redirect-badge")).toBeNull();
    expect(getMemoryById).not.toHaveBeenCalled();
  });

  it("opens the original by ID even if the writer and key are blank", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...REDIRECTED, canonical_key: "" });
    vi.mocked(getMemoryById).mockResolvedValueOnce({ ...ORIGINAL, memory_key: "", agent: "" });
    seed("viewer");
    await open();
    const target = screen.getByRole("region", { name: "Original memory" });
    expect(within(target).getByText("ID m-2")).toBeVisible();
    await userEvent.click(within(target).getByRole("button", { name: "Open original" }));
    await waitFor(() =>
      expect(useStore.getState()).toMatchObject({
        inspectedMemoryKey: "",
        inspectedAgent: "",
        inspectedScope: { exact: true, memoryId: ORIGINAL.memory_id },
      }),
    );
  });

  it("never follows just the name when a duplicate has no target ID", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...REDIRECTED, duplicate_of: "" });
    seed("viewer");
    await open();
    expect(screen.queryByTestId("redirect-badge")).toBeNull();
    expect(screen.getByText(/original memory ID is unavailable/)).toBeVisible();
    expect(getMemoryById).not.toHaveBeenCalled();
  });

  it("can retry a failed redirect lookup without leaving the copy", async () => {
    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    vi.mocked(getMemoryById).mockRejectedValueOnce(new Error("offline"));
    seed("viewer");
    await open();
    const badge = screen.getByTestId("redirect-badge");
    await userEvent.click(badge);
    expect(toastError).toHaveBeenCalled();
    expect(useStore.getState().inspectedMemoryKey).toBe("coffee_pref");
    await userEvent.click(badge);
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("prefs/coffee"));
    expect(getMemoryById).toHaveBeenCalledTimes(2);
  });

  it("ignores a second press and a late answer after leaving the copy", async () => {
    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    let reply: () => void = () => {};
    vi.mocked(getMemoryById).mockReturnValueOnce(
      new Promise((resolve) => {
        reply = () => resolve(ORIGINAL);
      }),
    );
    seed("viewer");
    await open();
    const badge = screen.getByTestId("redirect-badge");
    await userEvent.click(badge);
    expect(badge).toHaveAttribute("aria-busy", "true");
    await userEvent.click(badge);
    expect(getMemoryById).toHaveBeenCalledTimes(1);
    cleanup();
    useStore.getState().inspect("unrelated");
    await act(async () => reply());
    expect(useStore.getState().inspectedMemoryKey).toBe("unrelated");
  });

  it("a rename keeps the writer while an existing redirect can point to another writer", async () => {
    const owned = { ...identity, agent: "claude-code", user_id: "ada", session_id: "-" };
    seed("admin");
    vi.mocked(getMemory).mockResolvedValue({
      ...LIVE,
      agent: owned.agent,
      user_id: owned.user_id,
      session_id: owned.session_id,
    });
    render(<MemoryInspector identity={owned} memoryKey="coffee_pref" onClose={() => {}} onChanged={() => {}} />);
    await screen.findByText("oat milk, no sugar");
    await openRename();
    const form = screen.getByTestId("rename-form");
    await userEvent.click(within(form).getByRole("checkbox", { name: "Keep old key readable (redirect)" }));
    const input = within(form).getByLabelText("New key");
    await userEvent.clear(input);
    await userEvent.type(input, "prefs/coffee");
    await userEvent.click(within(form).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("prefs/coffee"));
    expect(useStore.getState()).toMatchObject({
      inspectedAgent: "claude-code",
      inspectedOwner: { user_id: "ada", session_id: "-" },
      inspectedScope: { memoryId: MOVED.memory_id, exact: true },
    });
    cleanup();

    vi.mocked(getMemory).mockResolvedValue(REDIRECTED);
    render(<MemoryInspector identity={owned} memoryKey="coffee_pref" onClose={() => {}} onChanged={() => {}} />);
    await userEvent.click(await screen.findByTestId("redirect-badge"));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "prefs/coffee",
      inspectedAgent: "cafe",
      inspectedOwner: { user_id: "lee", session_id: "s-9" },
    });
  });

  it("a live row has no badge, and a viewer's rename is unavailable", async () => {
    seed("viewer");
    await open();
    expect(screen.queryByTestId("redirect-badge")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await screen.findByRole("menuitem", { name: "Copy as text" });
    const rename = screen.getByRole("menuitem", { name: "Rename" });
    expect(rename).toHaveAccessibleDescription("Needs writer on team-alerts. An admin of it can grant that.");
    await userEvent.click(rename);
    expect(screen.queryByTestId("rename-form")).toBeNull();
    expect(moveMemory).not.toHaveBeenCalled();
  });
});
