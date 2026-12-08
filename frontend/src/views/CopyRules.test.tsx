import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, listMine, type MyNamespaceEntry, type WhoAmI } from "../api";
import { listAuditLog, type AuditEntry } from "../api/audit";
import { deleteCopyRule, listCopyRules, runCopyRule, setCopyRule, type CopyRule } from "../api/copyRules";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { ToastViewport } from "../components/Toast";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { CopyRules } from "./CopyRules";

// The Copy rules page: a namespace's rules with what each selects in words, what the
// rule's owner, another writer, an admin and a viewer may each do with one, what the
// page says with no rule, on a refusal and on a server that does not serve copy rules, and
// the records of past previews and runs, read when their section is opened.

vi.mock("../api/copyRules", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/copyRules")>()),
  listCopyRules: vi.fn(),
  setCopyRule: vi.fn(),
  deleteCopyRule: vi.fn(),
  runCopyRule: vi.fn(),
}));
// Past runs reads the audit log: the read is the one the client's own function makes.
vi.mock("../api/audit", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/audit")>()),
  listAuditLog: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => []),
}));

const ABSENT = "Copy rules are not available on this deployment yet.";
const DESCRIPTION =
  "A copy rule proposes memories from another namespace to this one's reviewers. It approves nothing and gives nobody access to the source. To limit what agents may write here, use a guardrail policy.";
const UNREADABLE = "This server cannot read what this rule selects.";
const OLGA = "olga@example.com";
const PAVEL = "pavel@example.com";

const person = (subject: string): WhoAmI => ({
  authenticated: true,
  subject,
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
});

const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const RUNBOOKS: CopyRule = {
  rule_id: "runbooks",
  from_namespace: "ops",
  conditions: { key_prefix: "runbooks/", tags_all: ["reviewed", "public"], pinned: true },
  enabled: true,
  revision: 3,
  owner: OLGA,
  created_at: "2026-03-04T10:00:00",
  updated_at: "2026-03-05T10:00:00",
  readable: true,
};

const DECISIONS: CopyRule = {
  rule_id: "decisions",
  from_namespace: "platform",
  conditions: { memory_type: "decision", updated_within_days: 30 },
  enabled: false,
  revision: 1,
  owner: PAVEL,
  created_at: "2026-03-01T08:00:00",
  updated_at: "2026-03-01T08:00:00",
  readable: true,
};

/** A rule a later build saved with a condition this server does not know. */
const LATER: CopyRule = {
  rule_id: "later",
  from_namespace: "ops",
  conditions: { key_prefix: "runbooks/", read_by_at_least: 3 },
  enabled: true,
  revision: 2,
  owner: OLGA,
  created_at: "2026-03-06T08:00:00",
  updated_at: "2026-03-06T08:00:00",
  readable: false,
};

const absent = () => new ApiError({ status: 404, code: "NOT_FOUND", message: "no such operation" });
const refused = () =>
  new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "another person owns this copy rule" });

/** Who is signed in, and their role on the namespace the page reads. */
function seed(subject: string, role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      authed: true,
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person(subject),
      myNamespaces: [member(role)],
      deniedNamespace: null,
      view: "copy-rules",
    });
  });
}

const table = () => screen.findByRole("table", { name: "Copy rules" });
const rowOf = async (name: string) => {
  const row = (await within(await table()).findByText(name)).closest("tr");
  if (!row) throw new Error(`no row for ${name}`);
  return row;
};

/** The page in the main region, with the confirm dialog and the toasts App mounts beside it. */
const page = () =>
  render(
    <>
      <main id="main">
        <CopyRules />
      </main>
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );

type User = ReturnType<typeof userEvent.setup>;

/** A rule's menu, open: its items by name. */
async function menuOf(user: User, rule: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${rule}` }));
  return {
    revise: await screen.findByRole("menuitem", { name: "Revise…" }),
    remove: await screen.findByRole("menuitem", { name: "Delete…" }),
  };
}

describe("CopyRules", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    seed(OLGA, "writer");
    vi.mocked(listMine).mockResolvedValue([]);
    vi.mocked(listCopyRules).mockResolvedValue({ rules: [DECISIONS, RUNBOOKS] });
    vi.mocked(setCopyRule).mockImplementation(async (_id, body) => ({
      rule: { ...RUNBOOKS, ...body },
      revised: false,
    }));
    vi.mocked(deleteCopyRule).mockImplementation(async (_id, ruleId) => ({ rule_id: ruleId, deleted: true }));
    vi.mocked(listAuditLog).mockResolvedValue({ rows: [], next_cursor: null });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null });
  });

  // Fails if a column is missing, a rule's conditions are not worded, or the page reads
  // the rules more than once.
  it("lists each rule with its source, owner, revision and what it selects", async () => {
    const { container } = page();
    const runbooks = await rowOf("runbooks");
    expect(vi.mocked(listCopyRules)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listCopyRules).mock.calls[0][0]).toMatchObject({ org: "acme", namespace: "team" });
    expect(
      within(await table())
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["Rule", "From", "Selects", "Owner", "Revision", "Enabled", "Actions"]);
    expect(within(runbooks).getByText("ops")).toBeInTheDocument();
    expect(
      within(runbooks).getByText("key starts with runbooks/; has all of: reviewed, public; pinned"),
    ).toBeInTheDocument();
    expect(within(runbooks).getByText(OLGA).closest(".agent-badge")).not.toBeNull();
    expect(within(runbooks).getByText("3")).toBeInTheDocument();
    expect(within(runbooks).getByRole("switch", { name: "runbooks enabled" })).toBeChecked();

    const decisions = await rowOf("decisions");
    expect(within(decisions).getByText("platform")).toBeInTheDocument();
    expect(within(decisions).getByText("type decision; updated in the last 30 days")).toBeInTheDocument();
    expect(within(decisions).getByText(PAVEL)).toBeInTheDocument();
    expect(within(decisions).getByText("Paused")).toBeInTheDocument();
    // The description sits under the tabs, once, and the tab is the current one.
    expect(screen.getAllByText(DESCRIPTION)).toHaveLength(1);
    expect(screen.getByRole("tab", { name: "Copy rules" })).toHaveAttribute("aria-current", "page");
    expect(screen.getAllByRole("button", { name: "Add copy rule" })).toHaveLength(1);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if an empty answer renders a table or two primary buttons, if Past runs is not
  // offered or reads before it is opened, or if the first save leaves the focus on the
  // page's body.
  it("shows the empty state with Add", async () => {
    vi.mocked(listCopyRules).mockResolvedValue({ rules: [] });
    vi.mocked(listMine).mockResolvedValue([{ ...member("viewer"), namespace: "ops" }]);
    const user = userEvent.setup();
    const { container } = page();
    expect(await screen.findByRole("heading", { name: "No copy rules" })).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getAllByText(DESCRIPTION)).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Add copy rule" })).toHaveLength(1);
    // The records of a deleted rule outlive it, so Past runs is offered with no rule listed.
    const past = screen.getByRole("button", { name: "Past runs" });
    expect(past).toHaveAttribute("aria-expanded", "false");
    expect(vi.mocked(listAuditLog)).not.toHaveBeenCalled();
    await user.click(past);
    await waitFor(() => expect(vi.mocked(listAuditLog)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(listAuditLog).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    expect(await screen.findByText("No previews or runs in the last 90 days.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Add copy rule" }));
    const dialog = await screen.findByRole("dialog", { name: "Add copy rule" });
    expect(await axeViolations(container)).toEqual([]);

    // The first save draws the table in the empty state's place. The button that opened
    // the dialog leaves with the empty state, so the page's heading takes the focus.
    await user.type(within(dialog).getByLabelText("Name"), "runbooks");
    const source = within(dialog).getByLabelText("From");
    await waitFor(() => expect(source).toBeEnabled());
    await user.click(source);
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await user.click(await within(options).findByText("ops"));
    await user.click(within(dialog).getByRole("checkbox", { name: "Pinned only" }));
    await user.click(within(dialog).getByRole("button", { name: "Add copy rule" }));
    await rowOf("runbooks");
    await waitFor(() => expect(screen.getByRole("heading", { level: 1 })).toHaveFocus());
    expect(screen.getAllByRole("button", { name: "Add copy rule" })).toHaveLength(1);
  });

  // Fails if the unknown-operation answer renders as an error, or offers Retry or Add.
  it("a server without copy rules says so", async () => {
    vi.mocked(listCopyRules).mockRejectedValue(absent());
    page();
    expect(await screen.findByText(ABSENT)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add copy rule" })).toBeNull();
    expect(screen.queryByText(DESCRIPTION)).toBeNull();
  });

  // Fails if a refusal reads as an empty list or as the absent state, or Retry reads nothing.
  it("words a refused read, and Retry reads again", async () => {
    vi.mocked(listCopyRules).mockRejectedValueOnce(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "this token is narrowed below team" }),
    );
    page();
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByText("Couldn't load copy rules")).toBeInTheDocument();
    expect(within(alert).getByText(/this token is narrowed below team/)).toBeInTheDocument();
    expect(screen.queryByText("No copy rules")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add copy rule" })).toBeNull();
    await userEvent.setup().click(within(alert).getByRole("button", { name: "Retry" }));
    await rowOf("runbooks");
    expect(vi.mocked(listCopyRules)).toHaveBeenCalledTimes(2);
  });

  // Fails if another writer can toggle or revise a rule they do not own.
  it("only the owner gets the switch and Revise", async () => {
    const user = userEvent.setup();
    page();
    // Olga owns runbooks: its switch, and Revise opens the dialog.
    expect(within(await rowOf("runbooks")).getByRole("switch")).toBeInTheDocument();
    // Pavel owns decisions: Olga, a writer too, reads its state and cannot revise it.
    const decisions = await rowOf("decisions");
    expect(within(decisions).queryByRole("switch")).toBeNull();
    expect(within(decisions).getByText("Paused")).toBeInTheDocument();
    const { revise } = await menuOf(user, "decisions");
    expect(revise).toHaveAttribute("aria-disabled", "true");
    expect(revise).toHaveAccessibleDescription(`Only its owner, ${PAVEL}, changes this rule.`);
    await user.click(revise);
    expect(screen.queryByRole("dialog", { name: "Revise copy rule" })).toBeNull();
    await user.keyboard("{Escape}");

    const own = await menuOf(user, "runbooks");
    expect(own.revise).not.toHaveAttribute("aria-disabled");
    await user.click(own.revise);
    expect(await screen.findByRole("dialog", { name: "Revise copy rule" })).toBeInTheDocument();
    expect(vi.mocked(setCopyRule)).not.toHaveBeenCalled();
  });

  // Fails if a writer can delete another person's rule, or an admin cannot.
  it("an administrator deletes another person's rule and a writer cannot", async () => {
    const user = userEvent.setup();
    page();
    const asWriter = await menuOf(user, "decisions");
    expect(asWriter.remove).toHaveAttribute("aria-disabled", "true");
    expect(asWriter.remove).toHaveAccessibleDescription(
      `Only its owner, ${PAVEL}, or an admin of team deletes this rule.`,
    );
    await user.click(asWriter.remove);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(deleteCopyRule)).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");

    seed(OLGA, "admin");
    const asAdmin = await menuOf(user, "decisions");
    expect(asAdmin.remove).not.toHaveAttribute("aria-disabled");
    // An admin still does not revise or switch another person's rule.
    expect(asAdmin.revise).toHaveAttribute("aria-disabled", "true");
    await user.click(asAdmin.remove);
    const confirm = await screen.findByRole("dialog", { name: "Delete copy rule decisions?" });
    expect(within(confirm).getByText("Memories it already copied stay.")).toBeInTheDocument();
    await user.click(within(confirm).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(vi.mocked(deleteCopyRule)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(deleteCopyRule).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      "decisions",
    ]);
    // The row leaves the table, and nothing is read again for it.
    await waitFor(() => expect(within(screen.getByRole("table")).queryByText("decisions")).toBeNull());
    expect(await rowOf("runbooks")).toBeInTheDocument();
    expect(vi.mocked(listCopyRules)).toHaveBeenCalledTimes(1);
  });

  // Fails if a viewer is offered a write, or Add disappears without its reason.
  it("a viewer sees the rules and Add is unavailable with its reason", async () => {
    seed(OLGA, "viewer");
    const user = userEvent.setup();
    page();
    const runbooks = await rowOf("runbooks");
    expect(within(runbooks).getByText("key starts with runbooks/; has all of: reviewed, public; pinned")).toBeVisible();
    // Even the rule's owner reads its state while a viewer.
    expect(within(runbooks).queryByRole("switch")).toBeNull();
    expect(within(runbooks).getByText("On")).toBeInTheDocument();
    const needs = "Needs writer on team. An admin of it can grant that.";
    const add = screen.getByRole("button", { name: "Add copy rule" });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveAccessibleDescription(needs);
    await user.click(add);
    expect(screen.queryByRole("dialog")).toBeNull();
    const { revise, remove } = await menuOf(user, "runbooks");
    expect(revise).toHaveAttribute("aria-disabled", "true");
    expect(remove).toHaveAttribute("aria-disabled", "true");
    expect(revise).toHaveAccessibleDescription(needs);
  });

  // Fails if a toggle changes the body: the conditions would differ and the revision move.
  it("a toggle sends the stored conditions unchanged", async () => {
    const user = userEvent.setup();
    page();
    const toggle = within(await rowOf("runbooks")).getByRole("switch", { name: "runbooks enabled" });
    await user.click(toggle);
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setCopyRule).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      { rule_id: "runbooks", from_namespace: "ops", conditions: RUNBOOKS.conditions, enabled: false },
    ]);
    // The same object the list answered: no key added, dropped or reordered.
    expect(vi.mocked(setCopyRule).mock.calls[0][1].conditions).toBe(RUNBOOKS.conditions);
    await waitFor(() => expect(screen.getByRole("switch", { name: "runbooks enabled" })).not.toBeChecked());
    // The row shows the server's answer, whose revision did not move.
    expect(within(await rowOf("runbooks")).getByText("3")).toBeInTheDocument();
    expect(vi.mocked(listCopyRules)).toHaveBeenCalledTimes(1);
  });

  // Fails if a refused toggle leaves the switch where the press put it, or says nothing.
  it("a refused toggle restores the switch and words the reason", async () => {
    vi.mocked(setCopyRule).mockRejectedValue(refused());
    const user = userEvent.setup();
    page();
    await user.click(within(await rowOf("runbooks")).getByRole("switch", { name: "runbooks enabled" }));
    expect(await screen.findByText(/Couldn't pause runbooks/)).toBeInTheDocument();
    expect(screen.getByText(/another person owns this copy rule/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("switch", { name: "runbooks enabled" })).toBeChecked());
  });

  // Fails if an unreadable rule is hidden, worded as the conditions the dashboard does
  // know, or can be switched or revised.
  it("an unreadable rule is listed and cannot be revised", async () => {
    // One the server marks, and one it reads whose condition this dashboard does not know.
    const unknown: CopyRule = { ...LATER, rule_id: "newer", readable: true };
    vi.mocked(listCopyRules).mockResolvedValue({ rules: [LATER, unknown] });
    const user = userEvent.setup();
    page();
    for (const name of ["later", "newer"]) {
      const row = await rowOf(name);
      expect(within(row).getByText(UNREADABLE)).toBeInTheDocument();
      expect(within(row).queryByText(/key starts with/)).toBeNull();
      // Its owner reads its state, and cannot save over it.
      expect(within(row).queryByRole("switch")).toBeNull();
      expect(within(row).getByText("On")).toBeInTheDocument();
      const { revise, remove } = await menuOf(user, name);
      expect(revise).toHaveAttribute("aria-disabled", "true");
      expect(revise).toHaveAccessibleDescription(UNREADABLE);
      // Its owner can still delete it.
      expect(remove).not.toHaveAttribute("aria-disabled");
      await user.click(revise);
      expect(screen.queryByRole("dialog")).toBeNull();
      await user.keyboard("{Escape}");
    }
    expect(vi.mocked(setCopyRule)).not.toHaveBeenCalled();
  });

  // Fails if a writer who does not own a rule cannot preview it, if the preview opens for
  // another rule, or if a viewer is offered a preview the server refuses.
  it("a writer previews any rule and a viewer sees why not", async () => {
    vi.mocked(runCopyRule).mockResolvedValue({
      rule_id: "decisions",
      revision: 1,
      from_namespace: "platform",
      conditions_sha256: "c".repeat(64),
      matched: 0,
      would_apply: 0,
      noop: 0,
      refused: 0,
      already_copied: 0,
      truncated: false,
      reasons: {},
      rows: [],
      dry_run: true,
      applied: 0,
      failed: 0,
      pending: 0,
    });
    const user = userEvent.setup();
    page();
    // Pavel's rule: Olga, a writer, previews it and cannot run it.
    await user.click(await screen.findByRole("button", { name: "Actions for decisions" }));
    const preview = await screen.findByRole("menuitem", { name: "Preview…" });
    expect(preview).not.toHaveAttribute("aria-disabled");
    await user.click(preview);
    const dialog = await screen.findByRole("dialog", { name: "Preview copy rule" });
    expect(await within(dialog).findByText("Nothing new to propose.", { selector: "li" })).toBeInTheDocument();
    expect(vi.mocked(runCopyRule).mock.calls[0].slice(0, 2)).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      { ruleId: "decisions", limit: 200 },
    ]);
    expect(await screen.findByRole("button", { name: "Propose memories" })).toHaveAccessibleDescription(
      `Only its owner, ${PAVEL}, runs this rule.`,
    );
    // The footer's Close, after the dialog's own in its header.
    await user.click(within(dialog).getAllByRole("button", { name: "Close" })[1]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // The page's load and the preview read nothing of the past runs.
    expect(vi.mocked(listAuditLog)).not.toHaveBeenCalled();

    seed(OLGA, "viewer");
    await user.click(await screen.findByRole("button", { name: "Actions for runbooks" }));
    const asViewer = await screen.findByRole("menuitem", { name: "Preview…" });
    expect(asViewer).toHaveAttribute("aria-disabled", "true");
    expect(asViewer).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    await user.click(asViewer);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(runCopyRule)).toHaveBeenCalledTimes(1);
  });
});

// Past runs: the records the namespace's previews and runs left, under the rules.

const record = (ts: string, actor: string, subject: unknown): AuditEntry => ({
  ts,
  event_type: "memory.copy_rule.run",
  actor,
  subject: typeof subject === "string" ? subject : JSON.stringify(subject),
  request_id: `req-${ts}`,
});

const SUBJECT = {
  rule_id: "runbooks",
  revision: 3,
  conditions_sha256: "c".repeat(64),
  from_namespace: "ops",
  dry_run: true,
  matched: 9,
  would_apply: 4,
  applied: 0,
  failed: 0,
  noop: 3,
  refused: 2,
  already_copied: 0,
  pending: 1,
  truncated: false,
  reasons: { deferred: 1, pending: 2, collision: 2 },
};

const PAST_HEADS = ["When", "Rule and revision", "By", "Kind", "Proposed", "Held back", "Failed"];

/** The Past runs table's rows, each as its cells' text without the header Click UI repeats
 *  in a cell for its phone layout, and without the time, which moves with the clock. */
const pastRows = async () =>
  within(await screen.findByRole("table", { name: "Past runs" }))
    .getAllByRole("row")
    .slice(1)
    .map((r) =>
      within(r)
        .getAllByRole("cell")
        .map((c, i) => (c.textContent ?? "").replace(PAST_HEADS[i], ""))
        .slice(1),
    );

const openPast = async (user: User) => {
  const toggle = await screen.findByRole("button", { name: "Past runs" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  await user.click(toggle);
  return toggle;
};

describe("CopyRules: past runs", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    seed(OLGA, "viewer");
    vi.mocked(listMine).mockResolvedValue([]);
    vi.mocked(listCopyRules).mockResolvedValue({ rules: [DECISIONS, RUNBOOKS] });
    vi.mocked(listAuditLog).mockResolvedValue({ rows: [], next_cursor: null });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null });
  });

  // Fails when the page's load makes the read, or the read is not the namespace's run
  // records of the last 90 days, 50 a page.
  it("Past runs reads only when opened", async () => {
    const user = userEvent.setup();
    const { container } = page();
    await rowOf("runbooks");
    expect(vi.mocked(listCopyRules)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listAuditLog)).not.toHaveBeenCalled();
    const before = Date.now();
    const toggle = await openPast(user);
    await waitFor(() => expect(vi.mocked(listAuditLog)).toHaveBeenCalledTimes(1));
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const [scope, asked] = vi.mocked(listAuditLog).mock.calls[0];
    expect(scope).toEqual({ org: "acme", namespace: "team" });
    expect(asked).toMatchObject({
      event_type: "memory.copy_rule.run",
      limit: 50,
      fields: ["ts", "actor", "subject", "request_id"],
    });
    expect(asked?.cursor).toBeUndefined();
    const days = (before - new Date(asked?.since ?? "").getTime()) / 86_400_000;
    expect(days).toBeGreaterThan(89.99);
    expect(days).toBeLessThan(90.01);
    // The rules are not read again, and the open section passes axe.
    expect(vi.mocked(listCopyRules)).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("No previews or runs in the last 90 days.")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    // Closing drops the records, and each opening reads.
    await user.click(toggle);
    expect(screen.queryByText("No previews or runs in the last 90 days.")).toBeNull();
    await user.click(toggle);
    await waitFor(() => expect(vi.mocked(listAuditLog)).toHaveBeenCalledTimes(2));
  });

  // Fails when a withheld count reads as 0 or as a blank cell, or when the cells that
  // record a write into this namespace are lost with the source's counts.
  it("Past runs prints withheld in the Proposed and Held back cells of a withheld preview", async () => {
    const scoped = {
      rule_id: "runbooks",
      revision: 3,
      conditions_sha256: "c".repeat(64),
      from_namespace: "ops",
      pending: 1,
      source_counts: "withheld",
    };
    vi.mocked(listAuditLog).mockResolvedValueOnce({
      rows: [
        record("2026-03-05T12:00:00", PAVEL, { ...scoped, dry_run: true, applied: 0, failed: 0 }),
        record("2026-03-05T11:00:00", OLGA, { ...scoped, dry_run: false, applied: 4, failed: 1, applied_rows: [] }),
      ],
      next_cursor: null,
    });
    const user = userEvent.setup();
    const { container } = page();
    await openPast(user);
    expect(await pastRows()).toEqual([
      ["runbooks revision 3", PAVEL, "Preview", "withheld", "withheld", "0"],
      // A run's proposals were written here, so their count stays.
      ["runbooks revision 3", OLGA, "Run", "4", "withheld", "1"],
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a column is wrong, a preview is listed as a run, or a record whose subject
  // cannot be read breaks the list or reads as a row of zeros.
  it("lists previews and runs with their counts", async () => {
    vi.mocked(listAuditLog).mockResolvedValueOnce({
      rows: [
        record("2026-03-05T12:00:00", OLGA, {
          ...SUBJECT,
          dry_run: false,
          would_apply: 0,
          applied: 4,
          failed: 1,
          applied_rows: [],
        }),
        record("2026-03-05T11:00:00", PAVEL, SUBJECT),
        // A record of a server that only previewed says nothing of writing.
        record("2026-03-05T10:00:00", PAVEL, {
          rule_id: "decisions",
          revision: 1,
          would_apply: 2,
          noop: 0,
          refused: 0,
        }),
        record("2026-03-05T09:00:00", OLGA, "not json"),
        record("2026-03-05T08:00:00", PAVEL, { rule_id: "decisions" }),
      ],
      next_cursor: "older",
    });
    vi.mocked(listAuditLog).mockResolvedValueOnce({
      rows: [record("2026-03-04T08:00:00", OLGA, { ...SUBJECT, revision: 2, would_apply: 1 })],
      next_cursor: null,
    });
    const user = userEvent.setup();
    const { container } = page();
    const toggle = await openPast(user);
    const table = await screen.findByRole("table", { name: "Past runs" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(PAST_HEADS);
    expect(await pastRows()).toEqual([
      ["runbooks revision 3", OLGA, "Run", "4", "4", "1"],
      ["runbooks revision 3", PAVEL, "Preview", "4 would be", "4", "0"],
      ["decisions revision 1", PAVEL, "Preview", "2 would be", "0", "0"],
      // Unreadable: when and by whom, and nothing else.
      ["", OLGA, "", "", "", ""],
      ["", PAVEL, "", "", "", ""],
    ]);
    expect(within(table).getAllByRole("row")[1].querySelector("time")).not.toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    // The next, older page is asked for with the cursor, inside the same window, and its
    // rows follow the ones shown. The last page takes Load more away; the section's
    // heading takes the focus it held.
    const more = screen.getByRole("button", { name: "Load more" });
    more.focus();
    await user.click(more);
    await waitFor(() => expect(vi.mocked(listAuditLog)).toHaveBeenCalledTimes(2));
    const [first, second] = vi.mocked(listAuditLog).mock.calls.map((c) => c[1]);
    expect(second).toMatchObject({
      cursor: "older",
      since: first?.since,
      limit: 50,
      event_type: "memory.copy_rule.run",
    });
    await waitFor(async () => expect(await pastRows()).toHaveLength(6));
    expect((await pastRows()).at(-1)).toEqual(["runbooks revision 2", OLGA, "Preview", "1 would be", "4", "0"]);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Load more" })).toBeNull());
    await waitFor(() => expect(toggle).toHaveFocus());
  });

  // Fails when an empty answer renders a table, or a refusal reads as no runs.
  it("says when there are none", async () => {
    const user = userEvent.setup();
    page();
    await openPast(user);
    expect(await screen.findByText("No previews or runs in the last 90 days.")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Past runs" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    cleanup();

    // A refused read says the server's reason, and Retry reads again.
    vi.mocked(listAuditLog).mockRejectedValueOnce(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "this token is narrowed below team" }),
    );
    page();
    await openPast(user);
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByText("Couldn't load past runs")).toBeInTheDocument();
    expect(within(alert).getByText(/this token is narrowed below team/)).toBeInTheDocument();
    expect(screen.queryByText("No previews or runs in the last 90 days.")).toBeNull();
    // The rules stay listed over it.
    expect(await rowOf("runbooks")).toBeInTheDocument();
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No previews or runs in the last 90 days.")).toBeInTheDocument();
  });
});
