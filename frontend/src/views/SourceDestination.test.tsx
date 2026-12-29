// The Library's add-source dialog picks where the copies go: the place it opened from or a
// collection the person writes. Who can see the pick is read from the grants of the
// collection that exists and of each parent, a check answers for one pick and one audience,
// and Add reads the audience again and adds nothing when it changed or could not be read.
// From a person's own place nothing is picked: New collection makes the destination, whose
// first reads are read again while a replica has not caught up. Member access to a tracker's
// private teams is offered where the pick's source list offers it, a statement given for one
// pick is given again for the next, and one that names the readers is given again after Add
// could not confirm the readers. After such an Add the focus moves to that statement, else to
// Check, else to the destination's Retry, else to the select. New collection is drawn above
// an add raised over another dialog.
import { useMemo, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import type { CollectionCreated, CollectionEntry, GrantEntry } from "../api";
import { listConnections } from "../api/connections";
import {
  addKnowledgeSource,
  assignSource,
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  previewAssignment,
} from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import type { ModalProps } from "../components/ui/Modal";
import { repeatedTitles } from "../lib/collections";
import { ApiError } from "../lib/errors";
import {
  ATTENDEES_READ,
  KIND_OPTIONS,
  NO_SOURCE_SWITCHES,
  PRIVATE_TEAMS_ATTESTATION,
  PRIVATE_TEAMS_WORDS,
  privateRepositoriesLabel,
  SLACK_PRIVATE_WORDS,
  type SourceForm,
  type SourceSwitches,
  sourceAddBody,
} from "../lib/knowledgeSources";
import { needsRole } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { entry } from "../test/libraryCollections";
import { REFRESH_TRIES, REFRESH_WAIT_MS } from "./LibraryCollections";
import { AddSourceToDestination } from "./SourceDestination";

const api = vi.hoisted(() => ({
  listGrants: vi.fn(),
  isAuthDisabled: vi.fn(() => false),
  createCollection: vi.fn(),
  getNamespace: vi.fn(),
}));
vi.mock("../api", async (load) => ({ ...(await load<typeof import("../api")>()), ...api }));
vi.mock("../components/Toast", async (load) => ({
  ...(await load<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
vi.mock("../api/connections", async (load) => ({
  ...(await load<typeof import("../api/connections")>()),
  listConnections: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  assignSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
  previewAssignment: vi.fn(),
}));

const ORG = "acme";
const ME = "reader";
const LINK = "https://drive.google.com/file/d/selected-file/view";
const TEAM = entry("col-team", { title: "Team library" });
const RESEARCH = entry("col-research", { title: "Research", role: "writer" });
const SHARED = entry("col-shared", { title: "Shared", role: "viewer" });
const NOTES = entry("col-notes", { title: "Notes", role: "writer", parent: "col-shared" });
/** The person's own place: it takes no source, and its source list answers for the deployment. */
const OWN = "col-me-1a2b";
const ROWS = [TEAM, RESEARCH, SHARED, NOTES, entry(OWN, { personal: true })];
/** What `collection.create` answers for a collection the dialog makes at the top level. */
const PLANS: CollectionCreated = { namespace: "col-plans", parent: "", created: true, title: "Plans" };
const refused = (status: 403 | 404) =>
  new ApiError({ status, code: status === 403 ? "FORBIDDEN" : "NOT_FOUND", message: "not listed here yet" });

const grant = (subject: string, role: GrantEntry["role"] = "viewer"): GrantEntry => ({
  subject,
  role,
  status: "active",
  granted_at: "2026-09-17T14:50:28Z",
  granted_by: "ada",
});
/** The grants `grants.list` answers, by collection; a test changes them between Check and Add. */
let grantsAt: Record<string, GrantEntry[]>;

const CHANGED = "The account, destination or form changed since the check: check again.";
const hintFor = (title: string) =>
  `${title} gives you access through a group or a collection above it. A connected account needs a grant in your own name: ask an admin of ${title} to add you as a writer, or use a collection you created.`;

beforeEach(() => {
  vi.resetAllMocks();
  api.isAuthDisabled.mockReturnValue(false);
  api.getNamespace.mockImplementation(async ({ namespace }: { namespace: string }) => ({
    namespace,
    classification: "standard",
  }));
  grantsAt = {
    "col-team": [grant(ME, "admin")],
    "col-research": [grant(ME, "writer"), grant("bob")],
    "col-notes": [grant("group:writers", "writer")],
    "col-shared": [grant("carol"), grant("group:eng")],
  };
  api.listGrants.mockImplementation(async ({ namespace }: { namespace: string }) => ({
    rows: grantsAt[namespace] ?? [],
    next_cursor: null,
  }));
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { org: ORG, namespace: "col-team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: ME, org: ORG, roles: ["writer"] },
  });
  vi.mocked(listConnections).mockResolvedValue({
    connections: [
      {
        kind: "gdrive",
        connected: true,
        stored: true,
        connect_available: true,
        account_email: "reader@example.com",
        scopes: [],
        connect_url: "",
      },
    ],
  });
  vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [] });
  vi.mocked(parseKnowledgeSourceLinks).mockImplementation(async (_id, links) => ({
    links: links.map((link) => ({ link, kind: "gdrive", item: { type: "file", id: "selected-item" }, unreadable: "" })),
  }));
  vi.mocked(previewAssignment).mockResolvedValue({
    name: "notes",
    source_id: "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11",
    created: true,
    changed: true,
    access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: false },
    stores_copy: true,
    includes_later_matches: false,
    item_count: 1,
  });
  vi.mocked(assignSource).mockResolvedValue({
    name: "notes",
    source_id: "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11",
    created: true,
    changed: true,
  });
  vi.mocked(addKnowledgeSource).mockImplementation(async (id, _form, dry_run) => ({
    name: "selected",
    kind: "gdrive",
    namespace: id.namespace,
    config: {},
    probe: { documents: 0, more: false, sample: [], checked: 1, sampled: false },
    dry_run,
    access_rule: { reader_policy: "collection_wide", reason: "", stores_copy: true, later_matches: false, limits: [] },
  }));
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, identity: null, authed: false, sessionExpired: false });
});

type ListState = { rows: CollectionEntry[] | null; truncated?: boolean; error?: unknown };
/** Set by the harness: replaces the Library's list while the dialog is open. */
let setList: (list: ListState) => void;
/** Set by the harness: closes the dialog as the Library does when its place changes, with no
 *  `onOpenChange`. */
let leave: () => void;
const onAdded = vi.fn();
const onAssigned = vi.fn();
const onOpenPlace = vi.fn();
const onOpenChange = vi.fn();

function Harness({
  list,
  opened,
  own,
  admin,
  layer,
}: {
  list: ListState;
  /** Null from a person's own place, named by `own`. */
  opened: { namespace: string; label: string; noun: "collection" | "namespace"; switches?: SourceSwitches } | null;
  own?: string;
  admin: boolean;
  layer?: ModalProps["layer"];
}) {
  const [state, set] = useState(list);
  setList = set;
  // The Library closes the dialog by unmounting it: on its own close, and on a place change.
  const [shown, setShown] = useState(true);
  leave = () => setShown(false);
  // Memoized as the Library does: only a list read again gives new ones.
  const rows = useMemo(() => state.rows ?? [], [state.rows]);
  const repeated = useMemo(() => repeatedTitles(rows), [rows]);
  const byName = useMemo(() => new Map(rows.map((c) => [c.namespace, c])), [rows]);
  if (!shown) return null;
  return (
    <AddSourceToDestination
      org={ORG}
      opened={opened}
      own={own}
      admin={admin}
      destinations={{
        collections: {
          kept: state.rows ? { rows: state.rows, truncated: state.truncated ?? false } : null,
          error: state.error ?? null,
        },
        repeated,
        byName,
        onOpenPlace,
      }}
      onOpenChange={(v) => {
        onOpenChange(v);
        if (!v) setShown(false);
      }}
      onAdded={onAdded}
      onAssigned={onAssigned}
      layer={layer}
    />
  );
}

function open(
  over: Partial<{ list: ListState; opened: Parameters<typeof Harness>[0]["opened"]; admin: boolean }> = {},
) {
  render(
    <Harness
      list={over.list ?? { rows: ROWS }}
      opened={over.opened ?? { namespace: "col-team", label: "Team library", noun: "collection" }}
      admin={over.admin ?? true}
    />,
  );
}
/** The dialog as a person's own My files opens it: no opening place, nothing picked. */
async function openOwn(list: ListState = { rows: ROWS }) {
  render(<Harness list={list} opened={null} own={OWN} admin={false} />);
  // The form shows once the own place's source list said this deployment adds sources.
  await screen.findByRole("button", { name: /Destination/ });
}
const newCollection = () => screen.getByRole("button", { name: "New collection" });
/** Opens New collection and types `title`; `inside` picks its parent by title. */
async function typeCollection(title: string, inside?: string): Promise<HTMLElement> {
  await userEvent.click(newCollection());
  const dialog = await screen.findByRole("dialog", { name: "New collection" });
  fireEvent.change(within(dialog).getByRole("textbox", { name: "Title" }), { target: { value: title } });
  if (inside) {
    await userEvent.click(within(dialog).getByRole("button", { name: /Inside/ }));
    await waitFor(() => expect(items().map((i) => i.textContent)).toContain(inside));
    await userEvent.click(items().find((i) => i.textContent === inside) as HTMLElement);
  }
  return dialog;
}
/** New collection, then its own Create, which `answer` answers. */
async function create(title: string, answer: CollectionCreated, inside?: string) {
  const dialog = await typeCollection(title, inside);
  api.createCollection.mockResolvedValueOnce(answer);
  await userEvent.click(within(dialog).getByRole("button", { name: "Create" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "New collection" })).toBeNull());
}
/** The reads of `namespace`'s grants so far. */
const grantReads = (namespace: string) =>
  api.listGrants.mock.calls.filter(([id]) => (id as { namespace: string }).namespace === namespace).length;
const sourceReads = (namespace: string) =>
  vi.mocked(listKnowledgeSources).mock.calls.filter(([id]) => id.namespace === namespace).length;
const stays = (title: string) => [`${title} stays in Documents, with no source.`, "info"];
/** How many times the notice that `title` stays was said. */
const staysSaid = (title: string) =>
  vi.mocked(toast).mock.calls.filter(([text, tone]) => text === stays(title)[0] && tone === "info").length;
const select = () => screen.getByRole("button", { name: /Destination/ });
const items = () => [...document.querySelectorAll<HTMLElement>("[cui-select-item]")];
async function pick(label: string) {
  await userEvent.click(select());
  await waitFor(() => expect(items().map((i) => i.textContent)).toContain(label));
  await userEvent.click(items().find((i) => i.textContent === label) as HTMLElement);
}
/** The select's description: who can see the pick, and whether it takes a source. */
const described = () => document.getElementById(select().getAttribute("aria-describedby") ?? "") as HTMLElement;
/** Why an option is unavailable: its radio's description, "" with none. */
const reasonOf = (radio: HTMLElement) =>
  document.getElementById(radio.getAttribute("aria-describedby") ?? "")?.textContent ?? "";
const RECORDING = KIND_OPTIONS.find((o) => o.value === "recording")?.label ?? "";
/** Picks who reads a recording source's copies: Per item or Collection-wide. */
async function chooseReaders(option: string) {
  await userEvent.click(screen.getByRole("radio", { name: option }));
}
const alerts = () => screen.queryAllByRole("alert").map((a) => a.textContent ?? "");
async function fill() {
  await screen.findByText("Using reader@example.com.");
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "selected" } });
  fireEvent.input(screen.getByLabelText(/^Content links/), { target: { value: LINK } });
}
const checkButton = () => screen.getByRole("button", { name: "Check" });
const addButton = () => screen.getByRole("button", { name: "Add source" });
async function check() {
  await waitFor(() => expect(checkButton()).toBeEnabled());
  fireEvent.click(checkButton());
  await screen.findByText(/Access checked for 1 item/);
  await waitFor(() => expect(addButton()).toBeEnabled());
}
const sentTo = () => vi.mocked(addKnowledgeSource).mock.calls.map(([id, , dry]) => [id.namespace, dry]);

/** The body the `n`th add call sent, built as the dialog's call builds it. */
function bodySent(n: number) {
  const call = vi.mocked(addKnowledgeSource).mock.calls[n];
  if (!call) throw new Error(`no add call ${n}`);
  return sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2]);
}
/** Checks where the form is, once Check is on, and waits for the `n`th add call. */
async function checkThere(n: number) {
  await waitFor(() => expect(checkButton()).toBeEnabled());
  fireEvent.click(checkButton());
  await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(n));
}
/** A github source of a private repository: its check asks the readers' statement. */
const GITHUB_ASKED = {
  kind: "github",
  fill: () => {
    fireEvent.click(screen.getByRole("radio", { name: "GitHub issues" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "issues" } });
    fireEvent.change(screen.getByRole("textbox", { name: /^App ID/ }), { target: { value: "12345" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Installation ID" }), { target: { value: "42" } });
    fireEvent.change(screen.getByLabelText(/^App private key/), {
      target: { value: "-----BEGIN PRIVATE KEY-----a2V5...a2V5-----END PRIVATE KEY-----" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: /^Repositories/ }), { target: { value: "acme/secret" } });
  },
  answer: {
    name: "issues",
    kind: "github",
    probe: {
      documents: 1,
      more: false,
      sample: [],
      repositories: [{ repository: "acme/secret", id: 1001, private: true, installed: true }],
      checks: [{ name: "private_repositories", outcome: "attention" as const, detail: "acme/secret is private" }],
    },
  },
  statement: privateRepositoriesLabel(["acme/secret"]),
};
/** A slack channel: its check asks the statement that the members were told. */
const SLACK_ASKED = {
  kind: "slack",
  fill: () => {
    fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "chat" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Channels" }), { target: { value: "C0123ABCD" } });
    fireEvent.change(screen.getByLabelText(/^Bot token/), { target: { value: "xoxb-1234567890-abcdefghij" } });
  },
  answer: {
    name: "chat",
    kind: "slack",
    probe: { documents: 0, more: false, sample: [] },
    channels: [{ id: "C0123ABCD", name: "design", status: "ok", read_from: "" }],
    backfill_days: 30,
    notice: "Loom reads the public messages of this channel.",
  },
  statement: /^I've told the members of #design/,
};
/** Each add call answers `answer` for the place it names, with a rule this dashboard words. */
function answering(answer: typeof GITHUB_ASKED.answer | typeof SLACK_ASKED.answer) {
  vi.mocked(addKnowledgeSource).mockImplementation(async (id, _form, dry_run) => ({
    ...answer,
    namespace: id.namespace,
    config: {},
    dry_run,
    access_rule: {
      reader_policy: "collection_wide",
      reason: "",
      stores_copy: true,
      later_matches: false,
      limits: [],
    },
  }));
}
/** A collection under Shared the person administers, so a shared credential is theirs there. */
const DRAFTS = entry("col-drafts", { title: "Drafts", parent: "col-shared" });
/** How the read of Shared's grants fails at Add, and what the dialog says for Drafts. */
const DRAFTS_PARENT_UNREAD: [string, ApiError, string][] = [
  [
    "failed",
    new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    "Nothing was added. Couldn't read who can see Shared, a collection above Drafts: check again.",
  ],
  [
    "refused",
    new ApiError({ status: 403, code: "FORBIDDEN", message: "not a member" }),
    "Nothing was added. Who can see Shared, a collection above Drafts, isn't shown to you: check again.",
  ],
];
/** From here Shared's grants answer `error`; every other collection's as before. */
function parentUnread(error: ApiError) {
  api.listGrants.mockImplementation(async ({ namespace }: { namespace: string }) => {
    if (namespace === "col-shared") throw error;
    return { rows: grantsAt[namespace] ?? [], next_cursor: null };
  });
}

const WORKER_CHOICE = "A worker subject's connection";
const workerChoice = () => screen.getByRole("radio", { name: WORKER_CHOICE });
const reviewButton = () => screen.getByRole("button", { name: "Review" });
const saveButton = () => screen.getByRole("button", { name: "Save" });
/** The worker form's review panel. */
const reviewPanel = () =>
  screen
    .getAllByRole("status")
    .find((el) => el.tagName === "DIV" && el.className.includes("space-y-1") && !el.id) as HTMLElement;
/** Chooses the worker subject's connection and fills its form. */
async function fillAssignment() {
  await userEvent.click(await screen.findByRole("radio", { name: WORKER_CHOICE }));
  const set = (name: string, value: string) => fireEvent.change(screen.getByLabelText(name), { target: { value } });
  await screen.findByLabelText("Worker subject");
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "notes" } });
  set("Worker subject", "sa:fleet:scout");
  set("Reader", "wiki_pages");
  set("Connection reference", "conn-7");
  set("Generation", "3");
  set("Profile digest", "ab".repeat(32));
  set("Items", "page-1");
  fireEvent.click(screen.getByRole("radio", { name: "Every item is meant for the whole namespace" }));
}
async function reviewAssignment() {
  await waitFor(() => expect(reviewButton()).toBeEnabled());
  fireEvent.click(reviewButton());
  await waitFor(() => expect(saveButton()).toBeEnabled());
}
const assignedTo = () => [
  ...vi.mocked(previewAssignment).mock.calls.map(([id]) => ["preview", id.namespace]),
  ...vi.mocked(assignSource).mock.calls.map(([id]) => ["assign", id.namespace]),
];

describe("the add-source dialog's destination", () => {
  it("a destination changed after a check asks for a new check", async () => {
    open();
    await fill();
    await check();
    await pick("Research");
    expect(addButton()).toBeDisabled();
    expect(screen.getByText(CHANGED)).toHaveAttribute("role", "status");
    // The name and the links outlive the pick.
    expect(screen.getByLabelText(/^Name/)).toHaveValue("selected");
    expect(screen.getByLabelText(/^Content links/)).toHaveValue(LINK);
    fireEvent.click(addButton());
    expect(sentTo()).toEqual([["col-team", true]]);
  });

  it("Check and Add send the destination picked", async () => {
    open();
    expect(screen.getByRole("dialog", { name: "Add a document source" })).toBeInTheDocument();
    await pick("Research");
    await fill();
    await check();
    expect(parseKnowledgeSourceLinks).toHaveBeenCalledWith({ org: ORG, namespace: "col-research" }, [LINK], {
      signal: expect.any(AbortSignal),
    });
    // The review: where, who can see it, the account, the probe, then the server's rule.
    const review = screen.getByText(/Access checked for 1 item/).closest('[role="status"]') as HTMLElement;
    expect([...review.querySelectorAll("p")].map((p) => p.textContent)).toEqual([
      "Destination: Research",
      "Who can see it: You and bob · 2 people granted here",
      "Account: reader@example.com",
      "Access checked for 1 item. This check does not import documents.",
      "Of the people who can see Research:",
      "Everyone who can see this collection can read the copies. The provider's permissions are not checked.",
      "Only the files selected are imported.",
    ]);
    expect(await axeViolations(document.body)).toEqual([]);
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith(
        "selected",
        { namespace: "col-research", title: "Research" },
        true,
        true,
        "",
      ),
    );
    expect(sentTo()).toEqual([
      ["col-research", true],
      ["col-research", false],
    ]);
    // The place the dialog opened from takes sources already: only the pick's list is read.
    expect(vi.mocked(listKnowledgeSources).mock.calls.map(([id]) => id.namespace)).toEqual(["col-research"]);
  });

  it("a grant changed since the check drops it and adds nothing", async () => {
    open();
    await fill();
    await check();
    grantsAt["col-team"] = [grant(ME, "admin"), grant("mallory")];
    await userEvent.click(addButton());
    const line = await screen.findByText(
      "Who can see Team library changed since the check. Nothing was added: check again.",
    );
    expect(line).toHaveAttribute("role", "status");
    expect(sentTo()).toEqual([["col-team", true]]);
    expect(onAdded).not.toHaveBeenCalled();
    expect(addButton()).toBeDisabled();
    await waitFor(() => expect(checkButton()).toHaveFocus());
    // The line under the select is the audience just read.
    expect(described()).toHaveTextContent("You and mallory");
    // A new check answers for the audience as it is now, and its Add goes through.
    await check();
    await userEvent.click(addButton());
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
  });

  it("a failed read at Add adds nothing", async () => {
    open();
    await fill();
    await check();
    api.listGrants.mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    );
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(
        screen
          .getAllByRole("alert")
          .some((a) => /^Nothing was added\. Couldn't read who can see Team library:/.test(a.textContent ?? "")),
      ).toBe(true),
    );
    expect(addButton()).toBeDisabled();
    // Check waits for the audience too: it is unread until Retry answers, so Retry has the focus.
    expect(checkButton()).toBeDisabled();
    const retry = within(described()).getByRole("button", { name: "Retry" });
    await waitFor(() => expect(retry).toHaveFocus());
    await userEvent.click(retry);
    await check();
    // A refused read is worded as one, and adds nothing either.
    api.listGrants.mockRejectedValueOnce(new ApiError({ status: 403, code: "FORBIDDEN", message: "not a member" }));
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(
        screen
          .getAllByRole("alert")
          .some((a) => /^Nothing was added\. Who can see Team library isn't shown to you:/.test(a.textContent ?? "")),
      ).toBe(true),
    );
    // A refused read offers no Retry, and Check waits for the audience: the select has the focus.
    expect(within(described()).queryByRole("button", { name: "Retry" })).toBeNull();
    expect(checkButton()).toBeDisabled();
    await waitFor(() => expect(select()).toHaveFocus());
    expect(sentTo().filter(([, dry]) => !dry)).toEqual([]);
    expect(onAdded).not.toHaveBeenCalled();
  });

  it.each([
    [
      "failed",
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
      "Nothing was added. Couldn't read who can see Shared, a collection above Notes: check again.",
    ],
    [
      "refused",
      new ApiError({ status: 403, code: "FORBIDDEN", message: "not a member" }),
      "Nothing was added. Who can see Shared, a collection above Notes, isn't shown to you: check again.",
    ],
  ])("a parent's %s read at Add is said as one and adds nothing", async (_what, error, said) => {
    open();
    await pick("Notes");
    await fill();
    await check();
    // From here the parent's grants are not read; the collection's own answer as before.
    api.listGrants.mockImplementation(async ({ namespace }: { namespace: string }) => {
      if (namespace === "col-shared") throw error;
      return { rows: grantsAt[namespace] ?? [], next_cursor: null };
    });
    await userEvent.click(addButton());
    await waitFor(() => expect(alerts()).toContain(said));
    expect(screen.queryByText(/changed since the check/)).toBeNull();
    expect(addButton()).toBeDisabled();
    await waitFor(() => expect(checkButton()).toHaveFocus());
    expect(sentTo().filter(([, dry]) => !dry)).toEqual([]);
    expect(onAdded).not.toHaveBeenCalled();
    // A parent the check found unread is the same audience at Add: that Add goes through.
    await check();
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith("selected", { namespace: "col-notes", title: "Notes" }, true, true, ""),
    );
  });

  it.each(DRAFTS_PARENT_UNREAD)(
    "a parent's %s read at Add clears the tracker's statement given while its readers were listed",
    async (_what, error, said) => {
      grantsAt["col-drafts"] = [grant(ME, "admin")];
      open({ list: { rows: [...ROWS, DRAFTS] } });
      await pick("Drafts");
      await trackerForNamespace();
      await userEvent.click(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION }));
      await checkThere(1);
      await waitFor(() => expect(addButton()).toBeEnabled());
      parentUnread(error);
      await userEvent.click(addButton());
      await waitFor(() => expect(alerts()).toContain(said));
      const statement = screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION });
      expect(statement).not.toBeChecked();
      expect(checkButton()).toBeDisabled();
      await waitFor(() => expect(statement).toHaveFocus());
      // Given again for the readers read now, it is sent with the next check and the add.
      await userEvent.click(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION }));
      await checkThere(2);
      await userEvent.click(addButton());
      await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
      expect(bodySent(2)).toMatchObject({ dry_run: false, kind_options: { private_teams_attested: true } });
      expect(sentTo()).toEqual([
        ["col-drafts", true],
        ["col-drafts", true],
        ["col-drafts", false],
      ]);
    },
  );

  it.each(DRAFTS_PARENT_UNREAD)(
    "a parent's %s read at Add clears the GitHub statement given while its readers were listed",
    async (_what, error, said) => {
      answering(GITHUB_ASKED.answer);
      grantsAt["col-drafts"] = [grant(ME, "admin")];
      open({ list: { rows: [...ROWS, DRAFTS] } });
      await pick("Drafts");
      GITHUB_ASKED.fill();
      await checkThere(1);
      await userEvent.click(await screen.findByRole("checkbox", { name: GITHUB_ASKED.statement }));
      await waitFor(() => expect(addButton()).toBeEnabled());
      parentUnread(error);
      await userEvent.click(addButton());
      await waitFor(() => expect(alerts()).toContain(said));
      await waitFor(() => expect(checkButton()).toHaveFocus());
      // The next check asks for it again before Add.
      await checkThere(2);
      const box = await screen.findByRole("checkbox", { name: GITHUB_ASKED.statement });
      expect(box).not.toBeChecked();
      expect(addButton()).toBeDisabled();
      await userEvent.click(box);
      await waitFor(() => expect(addButton()).toBeEnabled());
      await userEvent.click(addButton());
      await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
      expect(bodySent(2)).toMatchObject({ dry_run: false, kind_options: { private_repositories_attested: true } });
    },
  );

  it("a collection inside a shared one shows the parent's readers", async () => {
    open();
    await pick("Notes");
    await waitFor(() => expect(described()).toHaveTextContent("group writers, group eng and carol"));
    expect(described()).toHaveTextContent("Inherited from Shared");
    expect(described()).not.toHaveTextContent("Only you");
    expect(described()).toHaveAttribute("role", "status");
    expect(api.listGrants.mock.calls.map(([id]) => id.namespace)).toEqual(
      expect.arrayContaining(["col-notes", "col-shared"]),
    );
  });

  it("a collection that takes no source keeps Check off and says so", async () => {
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [], accepts_sources: false });
    open();
    await fill();
    await waitFor(() => expect(checkButton()).toBeEnabled());
    await pick("Research");
    expect(await screen.findByText("This collection takes no new document sources.")).toBeInTheDocument();
    await waitFor(() => expect(described()).toHaveTextContent("You and bob"));
    expect(checkButton()).toBeDisabled();
    // A source list that could not be read keeps Check off as well, and says why.
    vi.mocked(listKnowledgeSources).mockRejectedValue(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    );
    await pick("Notes");
    expect(await screen.findByText(/^Couldn't read whether Notes takes document sources: /)).toBeInTheDocument();
    expect(checkButton()).toBeDisabled();
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  it("a list cut short says so and keeps the opening place", async () => {
    open({ list: { rows: [TEAM, RESEARCH], truncated: true } });
    expect(
      screen.getByText("Not every collection is listed: there are more than the Documents page reads."),
    ).toBeVisible();
    expect(select()).toHaveTextContent("Team library");
    await userEvent.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toEqual(["Team library", "Research"]));
    await userEvent.keyboard("{Escape}");
    // While the list is read, and when its read failed, the opening place is still the pick.
    act(() => setList({ rows: null }));
    expect(screen.getByText("Reading the collections…")).toBeVisible();
    expect(select()).toHaveTextContent("Team library");
    act(() => setList({ rows: null, error: new Error("offline") }));
    expect(screen.getByText("The collections could not be read, so they are not listed here.")).toBeVisible();
    expect(select()).toHaveTextContent("Team library");
  });

  it("a pick the caller does not administer withdraws the shared credential and says so", async () => {
    open();
    await userEvent.click(await screen.findByRole("radio", { name: "Shared credential" }));
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: "typed-credential-7f3a" } });
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "selected" } });
    await pick("Research");
    expect(await screen.findByRole("radio", { name: "My connected account" })).toBeChecked();
    const said =
      "Only an admin of Research adds a source with a shared credential there: the account is now My connected account, and the typed credential was cleared.";
    expect(screen.getByText(said)).toHaveAttribute("role", "status");
    // Both stay listed, unavailable, with the reason.
    for (const name of ["Shared credential", RECORDING]) {
      const radio = screen.getByRole("radio", { name });
      expect(radio).toBeDisabled();
      expect(reasonOf(radio)).toBe(needsRole("admin", "Research", null));
    }
    expect(screen.getByLabelText(/^Name/)).toHaveValue("selected");
    // Back where the person is an admin the option returns, with nothing typed in it.
    await pick("Team library");
    // The line keeps naming the place that withdrew it until the account is chosen again.
    expect(screen.getByText(said)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    expect(screen.queryByText(said)).toBeNull();
    expect(screen.getByLabelText(/^Service account key/)).toHaveValue("");
    expect(document.body.textContent).not.toContain("typed-credential-7f3a");
  });

  it("a pick that withdraws the recording kind says which kind the form is on now", async () => {
    open();
    await userEvent.click(await screen.findByRole("radio", { name: RECORDING }));
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: "typed-credential-7f3a" } });
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "selected" } });
    await pick("Research");
    // A recording has no connected account, so its kind goes with the shared credential.
    await waitFor(() => expect(screen.getByRole("radio", { name: "Google Drive" })).toBeChecked());
    expect(screen.getByRole("radio", { name: RECORDING })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "My connected account" })).toBeChecked();
    const said =
      "Only an admin of Research adds a source with a shared credential there, the only account for Zoom transcripts: the kind is now Google Drive, the account is now My connected account, and the typed credential was cleared.";
    expect(screen.getByText(said)).toHaveAttribute("role", "status");
    expect(screen.getByLabelText(/^Name/)).toHaveValue("selected");
    // Back where the person is an admin the kind is theirs to choose again, with nothing typed in it.
    await pick("Team library");
    await userEvent.click(screen.getByRole("radio", { name: RECORDING }));
    expect(screen.queryByText(said)).toBeNull();
    expect(screen.getByLabelText(/^Read-only credential/)).toHaveValue("");
  });

  // Fails when a writer of the pick is not told why the worker subject's connection is
  // not theirs to choose, or is offered its form.
  it("a pick the caller does not administer lists the worker choice with its reason", async () => {
    open();
    await pick("Research");
    await waitFor(() => expect(workerChoice()).toBeDisabled());
    expect(reasonOf(workerChoice())).toBe(needsRole("admin", "Research", null));
    expect(screen.queryByLabelText("Worker subject")).toBeNull();
    // Where the person is an admin the choice says what it is.
    await pick("Team library");
    await waitFor(() => expect(workerChoice()).toBeEnabled());
    expect(reasonOf(workerChoice())).toMatch(/^A worker subject reads the documents through a connection/);
  });

  // Fails when a pick the caller does not administer keeps the worker form, says the
  // shared credential's sentence, or loses what was typed for the worker subject.
  it("a pick the caller does not administer withdraws the worker choice and keeps what was typed", async () => {
    open();
    await fillAssignment();
    await pick("Research");
    expect(await screen.findByRole("radio", { name: "My connected account" })).toBeChecked();
    const said =
      "Only an admin of Research assigns a source to a worker subject there: the account is now My connected account.";
    expect(screen.getByText(said)).toHaveAttribute("role", "status");
    expect(screen.queryByLabelText("Worker subject")).toBeNull();
    expect(screen.getByRole("button", { name: "Check" })).toBeInTheDocument();
    expect(screen.getByLabelText(/^Name/)).toHaveValue("notes");
    // Back where the person is an admin, the choice shows the draft again.
    await pick("Team library");
    await waitFor(() => expect(workerChoice()).toBeEnabled());
    await userEvent.click(workerChoice());
    expect(await screen.findByLabelText("Worker subject")).toHaveValue("sa:fleet:scout");
    expect(screen.getByLabelText("Profile digest")).toHaveValue("ab".repeat(32));
    expect(screen.getByLabelText("Items")).toHaveValue("page-1");
    expect(screen.queryByText(said)).toBeNull();
    expect(previewAssignment).not.toHaveBeenCalled();
  });

  // Fails when the review leaves out where the copies go or who can see that place, or
  // when a call goes to another place than the pick.
  it("a review names the destination, who can see it and the rule under it", async () => {
    open();
    await pick("Research");
    await pick("Team library");
    await fillAssignment();
    await reviewAssignment();
    const lines = [...reviewPanel().children].map((line) => line.textContent);
    expect(lines.slice(0, 3)).toEqual([
      "Destination: Team library",
      expect.stringMatching(/^Who can see it: /),
      "Of the people who can see Team library:",
    ]);
    expect(lines.slice(3)).toEqual([
      "Everyone who can see this collection can read the copies. The provider's permissions are not checked.",
      "Loom stores a copy of each document.",
      "Only the documents named here are imported.",
      "1 document named.",
    ]);
    expect(reviewPanel().querySelector("strong")).toHaveTextContent("Team library");
    await userEvent.click(saveButton());
    await waitFor(() => expect(onAssigned).toHaveBeenCalledTimes(1));
    expect(assignedTo()).toEqual([
      ["preview", "col-team"],
      ["assign", "col-team"],
    ]);
    expect(onAssigned).toHaveBeenCalledWith("notes", { namespace: "col-team", title: "Team library" }, true);
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  // Fails when a review made for one place can be saved to another.
  it("a change of the pick asks for a new review", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    open({ list: { rows: [...ROWS, entry("col-plans", { title: "Plans" })] } });
    await fillAssignment();
    await reviewAssignment();
    await pick("Plans");
    await waitFor(() => expect(reviewButton()).toBeEnabled());
    expect(saveButton()).toBeDisabled();
    expect(reviewPanel()).toBeEmptyDOMElement();
    expect(assignSource).not.toHaveBeenCalled();
  });

  // Fails when a source is assigned where other people can see it than the review said,
  // or where that could not be read again.
  it("an audience that changed, or could not be read again, saves nothing", async () => {
    open();
    await fillAssignment();
    await reviewAssignment();
    grantsAt["col-team"] = [grant(ME, "admin"), grant("mallory")];
    await userEvent.click(saveButton());
    const changed = await screen.findByText(
      "Who can see Team library changed since the review. Nothing was saved. Review again.",
    );
    expect(changed.closest('[role="status"]')).toBe(reviewPanel());
    expect(saveButton()).toBeDisabled();
    await waitFor(() => expect(reviewButton()).toHaveFocus());

    await reviewAssignment();
    expect(screen.queryByText(/changed since the review/)).toBeNull();
    api.listGrants.mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    );
    await userEvent.click(saveButton());
    const unread = await screen.findByText(
      "Who can see Team library could not be read again. Nothing was saved. Review again.",
    );
    expect(unread.closest('[role="status"]')).toBe(reviewPanel());
    // With its audience unread the pick is not ready: Review waits for the destination's Retry.
    expect(reviewButton()).toBeDisabled();
    expect(saveButton()).toBeDisabled();
    expect(assignSource).not.toHaveBeenCalled();
    expect(onAssigned).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Worker subject")).toHaveValue("sa:fleet:scout");
  });

  // Fails when a pick that stops being administered while a save is in flight takes the
  // form away: the save's answer would then be reported to nobody.
  it("a pick that stops being administered during a save keeps the form until the save answers", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    const plans = entry("col-plans", { title: "Plans" });
    open({ list: { rows: [...ROWS, plans] } });
    await pick("Plans");
    await fillAssignment();
    await reviewAssignment();
    let answer: (out: Awaited<ReturnType<typeof assignSource>>) => void = () => {};
    vi.mocked(assignSource).mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    await userEvent.click(saveButton());
    await waitFor(() => expect(assignSource).toHaveBeenCalledTimes(1));
    act(() => setList({ rows: [...ROWS, { ...plans, role: "writer" }] }));
    expect(screen.getByLabelText("Worker subject")).toBeInTheDocument();
    expect(workerChoice()).toBeChecked();
    await act(async () => answer({ name: "notes", source_id: "", created: true, changed: true }));
    await waitFor(() =>
      expect(onAssigned).toHaveBeenCalledWith("notes", { namespace: "col-plans", title: "Plans" }, true),
    );
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  // Fails when a save that is refused, or whose answer is lost, after its pick stopped
  // being administered leaves with the withdrawn form: the person would not learn that
  // nothing was saved, or that the source may be stored.
  it.each<[string, unknown, RegExp, boolean]>([
    [
      "a refusal",
      new ApiError({ status: 422, code: "BAD_CONFIG", message: "the document limit is above the deployment's" }),
      /the document limit is above the deployment's.* Nothing was saved\.$/,
      false,
    ],
    ["a lost answer", new TypeError("Failed to fetch"), /may still have committed|may have been saved/, true],
  ])(
    "a save that fails after its pick stopped being administered still says so: %s",
    async (_case, failure, words, lost) => {
      grantsAt["col-plans"] = [grant(ME, "admin")];
      const plans = entry("col-plans", { title: "Plans" });
      open({ list: { rows: [...ROWS, plans] } });
      await pick("Plans");
      await fillAssignment();
      await reviewAssignment();
      let fail: (e: unknown) => void = () => {};
      vi.mocked(assignSource).mockReturnValueOnce(new Promise((_resolve, reject) => (fail = reject)));
      await userEvent.click(saveButton());
      await waitFor(() => expect(assignSource).toHaveBeenCalledTimes(1));
      act(() => setList({ rows: [...ROWS, { ...plans, role: "writer" }] }));
      await act(async () => fail(failure));
      // The choice is withdrawn once the save has answered, and what it said stays.
      expect(
        await screen.findByText(
          "Only an admin of Plans assigns a source to a worker subject there: the account is now My connected account.",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByLabelText("Worker subject")).toBeNull();
      expect(alerts()).toHaveLength(1);
      expect(alerts()[0]).toMatch(words);
      if (lost) expect(onAssigned).toHaveBeenCalledWith("notes", { namespace: "col-plans", title: "Plans" }, false);
      else expect(onAssigned).not.toHaveBeenCalled();
      expect(onOpenChange).not.toHaveBeenCalledWith(false);
      expect(screen.getByLabelText(/^Name/)).toHaveValue("notes");
    },
  );

  // Fails when a save that found another audience, as its pick stopped being administered,
  // leaves with the withdrawn form without saying that nothing was saved.
  it("a save stopped by a changed audience after its pick stopped being administered still says so", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    const plans = entry("col-plans", { title: "Plans" });
    open({ list: { rows: [...ROWS, plans] } });
    await pick("Plans");
    await fillAssignment();
    await reviewAssignment();
    let answer: (out: { rows: GrantEntry[]; next_cursor: null }) => void = () => {};
    api.listGrants.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    await userEvent.click(saveButton());
    act(() => setList({ rows: [...ROWS, { ...plans, role: "writer" }] }));
    await act(async () => answer({ rows: [grant(ME, "writer"), grant("mallory")], next_cursor: null }));
    expect(
      await screen.findByText(
        "Only an admin of Plans assigns a source to a worker subject there: the account is now My connected account.",
      ),
    ).toBeInTheDocument();
    expect(alerts()).toEqual(["Who can see Plans changed since the review. Nothing was saved. Review again."]);
    expect(assignSource).not.toHaveBeenCalled();
    expect(onAssigned).not.toHaveBeenCalled();
  });

  it("says a connected account needs a grant in the person's own name", async () => {
    open();
    // Named as writer on the collection itself: nothing is said.
    await pick("Research");
    await waitFor(() => expect(described()).toHaveTextContent("You and bob"));
    expect(screen.queryByText(hintFor("Research"))).toBeNull();
    // Reached only through a group: said, and Check stays available for the server to decide.
    await pick("Notes");
    expect(await screen.findByText(hintFor("Notes"))).toBeInTheDocument();
    await fill();
    await waitFor(() => expect(checkButton()).toBeEnabled());
    // A viewer's row in their own name is not a writer's.
    grantsAt["col-research"] = [grant(ME), grant("bob")];
    await pick("Research");
    expect(await screen.findByText(hintFor("Research"))).toBeInTheDocument();
    // Rows cut short may hold the person's grant past the cut: nothing is said.
    api.listGrants.mockImplementation(async ({ namespace }: { namespace: string }) => ({
      rows: namespace === "col-notes" ? [grant("group:writers", "writer")] : (grantsAt[namespace] ?? []),
      next_cursor: namespace === "col-notes" ? "more" : null,
    }));
    await pick("Notes");
    await waitFor(() => expect(described()).toHaveTextContent("and more"));
    expect(screen.queryByText(hintFor("Notes"))).toBeNull();
  });

  it("a pick that leaves the list is cleared with its check", async () => {
    open();
    await pick("Research");
    await fill();
    await check();
    act(() => setList({ rows: ROWS.filter((c) => c.namespace !== "col-research") }));
    expect(await screen.findByText("That collection is no longer listed: pick another.")).toBeInTheDocument();
    expect(screen.getByText("Pick where the copies go.")).toHaveAttribute("role", "status");
    // No place is picked to name an admin of: what admins alone add stays unavailable, with no role reason.
    for (const name of ["Shared credential", RECORDING]) {
      const radio = screen.getByRole("radio", { name });
      expect(radio).toBeDisabled();
      expect(reasonOf(radio)).not.toContain("Needs admin on");
    }
    expect(screen.queryByText(CHANGED)).toBeNull();
    expect(addButton()).toBeDisabled();
    expect(checkButton()).toBeDisabled();
    fireEvent.click(addButton());
    expect(sentTo()).toEqual([["col-research", true]]);
    // A role revoked down to viewer leaves the list of destinations the same way.
    await pick("Notes");
    await waitFor(() => expect(checkButton()).toBeEnabled());
    act(() => setList({ rows: ROWS.map((c) => (c.namespace === "col-notes" ? { ...c, role: "viewer" } : c)) }));
    expect(await screen.findByText("That collection is no longer listed: pick another.")).toBeInTheDocument();
    expect(checkButton()).toBeDisabled();
  });

  it("a namespace reads no grants and says who reads it", async () => {
    open({ opened: { namespace: "docs", label: "docs", noun: "namespace" }, admin: false });
    expect(described()).toHaveTextContent("Whoever reads the namespace docs reads what it imports.");
    expect(select()).toHaveTextContent("Namespace docs");
    await fill();
    await check();
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith("selected", { namespace: "docs", title: "docs" }, true, true, ""),
    );
    expect(sentTo()).toEqual([
      ["docs", true],
      ["docs", false],
    ]);
    expect(api.listGrants).not.toHaveBeenCalled();
  });

  // Fails when the line under the select says a namespace's readers read what a recording
  // source keeps for each meeting's attendees, or keeps saying so once the namespace's
  // readers are chosen again.
  it("says each meeting's attendees read the copies a recording source keeps for them", async () => {
    open({ opened: { namespace: "docs", label: "docs", noun: "namespace" } });
    const namespaceReads = "Whoever reads the namespace docs reads what it imports.";
    await userEvent.click(await screen.findByRole("radio", { name: RECORDING }));
    await chooseReaders("Per item");
    expect(described()).toHaveTextContent(ATTENDEES_READ);
    expect(described()).not.toHaveTextContent(namespaceReads);
    await chooseReaders("Collection-wide");
    expect(described()).toHaveTextContent(namespaceReads);
    expect(described()).not.toHaveTextContent(ATTENDEES_READ);
  });

  // Fails when a collection's line about who can see it goes, with its Retry, or when the
  // attendees' line is left out under it.
  it("keeps who can see a collection above the attendees' line", async () => {
    open();
    await userEvent.click(await screen.findByRole("radio", { name: RECORDING }));
    await chooseReaders("Per item");
    await waitFor(() => expect(described()).toHaveTextContent("Only you"));
    const text = described().textContent ?? "";
    expect(text.indexOf(ATTENDEES_READ)).toBeGreaterThan(text.indexOf("Only you"));
  });
});

describe("the add-source dialog from a person's own My files", () => {
  it("opens with nothing picked and Check off, after one read of the own place's source list", async () => {
    await openOwn();
    expect(sourceReads(OWN)).toBe(1);
    expect(select()).toHaveTextContent("Pick a collection");
    expect(screen.getByText("Pick where the copies go.")).toHaveAttribute("role", "status");
    expect(screen.queryByText("That collection is no longer listed: pick another.")).toBeNull();
    // The form took the place of the line the dialog opened on: its first field has the focus.
    await waitFor(() => expect(select()).toHaveFocus());
    await fill();
    expect(checkButton()).toBeDisabled();
    // The person's own place is never a destination.
    await userEvent.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toEqual(["Research", "Notes", "Team library"]));
    expect(api.listGrants).not.toHaveBeenCalled();
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  it("self-service off offers no destination and no New collection", async () => {
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      enabled: true,
      sources: [],
      accepts_sources: false,
      self_service: false,
    });
    render(<Harness list={{ rows: ROWS }} opened={null} own={OWN} admin={false} />);
    expect(await screen.findByText("Adding document sources is turned off on this deployment.")).toBeVisible();
    const dialog = screen.getByRole("dialog", { name: "Add a document source" });
    for (const name of [/Destination/, "New collection", "Check", "Add source"]) {
      expect(within(dialog).queryByRole("button", { name })).toBeNull();
    }
    expect(within(dialog).getAllByRole("button", { name: "Close" }).length).toBeGreaterThan(0);
    // No form, so no account is read for it either.
    expect(listConnections).not.toHaveBeenCalled();
    expect(api.createCollection).not.toHaveBeenCalled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("an absent operation is said as one, and a failed read is retried into the form", async () => {
    vi.mocked(listKnowledgeSources).mockRejectedValueOnce(
      new ApiError({ status: 404, code: "UNKNOWN_OP", message: "no such operation" }),
    );
    const { unmount } = render(<Harness list={{ rows: ROWS }} opened={null} own={OWN} admin={false} />);
    expect(await screen.findByText("Document sources are not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "New collection" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    unmount();
    // Any other failure is worded, with Retry, and still offers nothing to make or check.
    vi.mocked(listKnowledgeSources).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    );
    render(<Harness list={{ rows: ROWS }} opened={null} own={OWN} admin={false} />);
    await waitFor(() =>
      expect(alerts().some((a) => a.startsWith("Couldn't read whether document sources can be added:"))).toBe(true),
    );
    for (const name of [/Destination/, "New collection", "Check"]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: /Destination/ })).toHaveTextContent("Pick a collection");
    expect(newCollection()).toBeEnabled();
  });

  it("Cancel before Create makes no collection and keeps the pick and its check", async () => {
    open();
    await fill();
    await check();
    const dialog = await typeCollection("Plans");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "New collection" })).toBeNull());
    expect(api.createCollection).not.toHaveBeenCalled();
    await waitFor(() => expect(newCollection()).toHaveFocus());
    expect(select()).toHaveTextContent("Team library");
    expect(screen.queryByText(CHANGED)).toBeNull();
    // The check that passed still stands: Add goes to the pick it answered for.
    expect(addButton()).toBeEnabled();
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith(
        "selected",
        { namespace: "col-team", title: "Team library" },
        true,
        true,
        "",
      ),
    );
    expect(toast).not.toHaveBeenCalled();
  });

  it("previews inherited readers without the parent's public grant", async () => {
    grantsAt["col-research"].push(grant("public"));
    await openOwn();
    const dialog = await typeCollection("Plans");
    const inside = within(dialog).getByRole("button", { name: /Inside/ });
    const hint = () => document.getElementById("create-collection-parent-hint");
    const line = () => document.getElementById("create-collection-parent-audience");
    // The top level has no parent: the hint says who reads it, and no grants are read.
    expect(hint()).toHaveTextContent(
      "Only you can read a new top-level collection until you share it. Existing collections keep their readers",
    );
    expect(line()).toBeNull();
    expect(api.listGrants).not.toHaveBeenCalled();
    await userEvent.click(inside);
    await waitFor(() => expect(items().map((i) => i.textContent)).toContain("Research"));
    await userEvent.click(items().find((i) => i.textContent === "Research") as HTMLElement);
    await waitFor(() => expect(line()).toHaveTextContent("You and bob"));
    expect(line()).toHaveTextContent("Access inherited from Research.");
    expect(line()).not.toHaveTextContent("Public access stays on the parent.");
    expect(line()).toHaveTextContent("2 people granted here");
    expect(hint()).toHaveTextContent(
      "Nested collections inherit grants to people, groups or the whole org. Public access stays on the parent. Existing collections may have additional readers.",
    );
    expect(inside.getAttribute("aria-describedby")?.split(" ")).toEqual([hint()?.id, line()?.id]);
    expect(await axeViolations(dialog)).toEqual([]);
    // Said before anything exists.
    expect(api.createCollection).not.toHaveBeenCalled();
  });

  it("Retry of the parent's readers keeps the focus on Inside", async () => {
    await openOwn();
    // Nothing is picked, so the parent's grants are the first read.
    api.listGrants.mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    );
    const dialog = await typeCollection("Plans", "Research");
    await userEvent.click(await within(dialog).findByRole("button", { name: "Retry" }));
    expect(within(dialog).getByRole("button", { name: /Inside/ })).toHaveFocus();
    await waitFor(() =>
      expect(document.getElementById("create-collection-parent-audience")).toHaveTextContent("You and bob"),
    );
  });

  it("selects the collection it created, from the create answer", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    // The Library's list is cut short and never holds the new collection.
    await openOwn({ rows: ROWS, truncated: true });
    await create("Plans", PLANS);
    expect(api.createCollection).toHaveBeenCalledWith("acme", "col-plans", {
      parent: "",
      description: "",
      title: "Plans",
      deriveName: true,
    });
    expect(select()).toHaveTextContent("Plans");
    await waitFor(() => expect(select()).toHaveFocus());
    await waitFor(() => expect(described()).toHaveTextContent("Only you"));
    await fill();
    await check();
    // The creator administers it: a shared credential is theirs to choose.
    expect(screen.getByRole("radio", { name: "Shared credential" })).toBeEnabled();
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith("selected", { namespace: "col-plans", title: "Plans" }, true, true, ""),
    );
    expect(sentTo()).toEqual([
      ["col-plans", true],
      ["col-plans", false],
    ]);
    // It holds a source now: the dialog closes, and nothing says it was left without one.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(staysSaid("Plans")).toBe(0);
  });

  it("offers the Library's row once the list holds the collection, and drops one the list loses", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    await create("Plans", PLANS);
    await waitFor(() => expect(described()).toHaveTextContent("Only you"));
    await fill();
    await check();
    const listedPlans = entry("col-plans", { title: "Plans" });
    act(() => setList({ rows: [...ROWS, listedPlans] }));
    // The same collection, the same audience: the check stands, and nothing is read again.
    expect(select()).toHaveTextContent("Plans");
    expect(addButton()).toBeEnabled();
    expect(grantReads("col-plans")).toBe(1);
    // Deleted since: the create answer does not bring it back.
    act(() => setList({ rows: ROWS }));
    expect(await screen.findByText("That collection is no longer listed: pick another.")).toBeInTheDocument();
    expect(addButton()).toBeDisabled();
  });

  it("a refused first read of a new collection is read again", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    // A replica that has not caught up refuses the first read of each: as a collection the
    // caller does not reach, and as a missing one.
    api.listGrants.mockImplementation(async ({ namespace }: { namespace: string }) => {
      if (namespace === "col-plans" && grantReads("col-plans") === 1) throw refused(403);
      return { rows: grantsAt[namespace] ?? [], next_cursor: null };
    });
    vi.mocked(listKnowledgeSources).mockImplementation(async ({ namespace }) => {
      if (namespace === "col-plans" && sourceReads("col-plans") === 1) throw refused(404);
      return { enabled: true, sources: [] };
    });
    await openOwn();
    await fill();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await create("Plans", PLANS);
      await waitFor(() => expect(described()).toHaveTextContent("Reading who can see it…"));
      expect(described()).toHaveAttribute("aria-busy", "true");
      expect(described()).not.toHaveTextContent("isn't shown to you");
      expect(described()).not.toHaveTextContent("takes no new document sources");
      expect(described()).not.toHaveTextContent("Couldn't read");
      expect(checkButton()).toBeDisabled();
      await act(() => vi.advanceTimersByTimeAsync(REFRESH_WAIT_MS + 100));
      await waitFor(() => expect(described()).toHaveTextContent("Only you"));
    } finally {
      vi.useRealTimers();
    }
    expect(grantReads("col-plans")).toBe(2);
    expect(sourceReads("col-plans")).toBe(2);
    await check();
  });

  it("a first read still refused after the last try shows as failed, with Retry", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    let caughtUp = false;
    api.listGrants.mockImplementation(async ({ namespace }: { namespace: string }) => {
      if (namespace === "col-plans" && !caughtUp) throw refused(403);
      return { rows: grantsAt[namespace] ?? [], next_cursor: null };
    });
    vi.mocked(listKnowledgeSources).mockImplementation(async ({ namespace }) => {
      if (namespace === "col-plans" && !caughtUp) throw refused(404);
      return { enabled: true, sources: [] };
    });
    await openOwn();
    await fill();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await create("Plans", PLANS);
      for (let i = 1; i < REFRESH_TRIES; i++) await act(() => vi.advanceTimersByTimeAsync(REFRESH_WAIT_MS + 100));
      await waitFor(() => expect(within(described()).getAllByRole("button", { name: "Retry" })).toHaveLength(2));
    } finally {
      vi.useRealTimers();
    }
    // The Library's bound, then no more reads until the person asks.
    expect(grantReads("col-plans")).toBe(REFRESH_TRIES);
    expect(sourceReads("col-plans")).toBe(REFRESH_TRIES);
    expect(within(described()).getByRole("alert")).toHaveTextContent(/^Couldn't read who can see it: /);
    expect(described()).toHaveTextContent("Couldn't read whether Plans takes document sources: ");
    // A failed read: neither refused for good, nor closed, nor an audience.
    for (const never of ["isn't shown to you", "takes no new document sources", "No members listed", "Only you"]) {
      expect(described()).not.toHaveTextContent(never);
    }
    expect(checkButton()).toBeDisabled();
    caughtUp = true;
    for (const retry of within(described()).getAllByRole("button", { name: "Retry" })) await userEvent.click(retry);
    await waitFor(() => expect(described()).toHaveTextContent("Only you"));
    expect(described()).not.toHaveTextContent("Couldn't read");
    await check();
  });

  it("a first grants read without the creator does not drop the check at Add", async () => {
    // The first read names no grant on the new collection; the next one names its creator.
    api.listGrants.mockImplementation(async ({ namespace }: { namespace: string }) => ({
      rows: namespace === "col-plans" && grantReads("col-plans") === 1 ? [] : (grantsAt[namespace] ?? []),
      next_cursor: null,
    }));
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    await fill();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await create("Plans", PLANS);
      await waitFor(() => expect(described()).toHaveTextContent("Reading who can see it…"));
      // No grant read is not an audience: no check can answer for it.
      expect(described()).not.toHaveTextContent("No members listed");
      expect(checkButton()).toBeDisabled();
      await act(() => vi.advanceTimersByTimeAsync(REFRESH_WAIT_MS + 100));
      await waitFor(() => expect(described()).toHaveTextContent("Only you"));
    } finally {
      vi.useRealTimers();
    }
    await check();
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith("selected", { namespace: "col-plans", title: "Plans" }, true, true, ""),
    );
    expect(screen.queryByText(/changed since the check/)).toBeNull();
  });

  it("a new collection inside a shared one shows the parent's readers", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    await create("Plans", { ...PLANS, parent: "col-research" }, "Research");
    expect(api.createCollection).toHaveBeenCalledWith(
      "acme",
      "col-plans",
      expect.objectContaining({ parent: "col-research" }),
    );
    expect(select()).toHaveTextContent("Plans");
    await waitFor(() => expect(described()).toHaveTextContent("You and bob"));
    expect(described()).toHaveTextContent("Inherited from Research");
    expect(described()).not.toHaveTextContent("Only you");
    expect(api.listGrants.mock.calls.map(([id]) => id.namespace)).toEqual(
      expect.arrayContaining(["col-plans", "col-research"]),
    );
  });

  it("says the collection stays when the dialog closes with no source", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    await create("Plans", PLANS);
    await fill();
    await check();
    // A failed Add keeps the collection picked and the form as it was.
    vi.mocked(addKnowledgeSource).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    );
    await userEvent.click(addButton());
    await waitFor(() => expect(alerts().length).toBeGreaterThan(0));
    expect(select()).toHaveTextContent("Plans");
    expect(screen.getByLabelText(/^Name/)).toHaveValue("selected");
    expect(screen.getByLabelText(/^Content links/)).toHaveValue(LINK);
    expect(toast).not.toHaveBeenCalledWith(...stays("Plans"));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(staysSaid("Plans")).toBe(1);
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onAdded).not.toHaveBeenCalled();
  });

  // Fails when a collection that now holds an assigned source, or may hold one whose
  // answer was lost, is reported as left with no source.
  it("a collection made in the dialog that took an assignment is not reported as empty", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    await create("Plans", PLANS);
    await fillAssignment();
    await reviewAssignment();
    vi.mocked(assignSource).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await userEvent.click(saveButton());
    await waitFor(() =>
      expect(onAssigned).toHaveBeenCalledWith("notes", { namespace: "col-plans", title: "Plans" }, false),
    );
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(staysSaid("Plans")).toBe(0);
  });

  it("says the collection stays when a place change closes the dialog", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    await create("Plans", PLANS);
    expect(staysSaid("Plans")).toBe(0);
    // Back or Forward with the dialog open: the Library unmounts it and asks for no close.
    act(() => leave());
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(staysSaid("Plans")).toBe(1);
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it("a place change with an add unanswered says nothing of the collection the add was sent to", async () => {
    grantsAt["col-drafts"] = [grant(ME, "admin")];
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    // Two collections made here: the second is the pick.
    await create("Drafts", { ...PLANS, namespace: "col-drafts", title: "Drafts" });
    await create("Plans", PLANS);
    await fill();
    await check();
    // The add is sent and has not answered when the Library leaves the place.
    vi.mocked(addKnowledgeSource).mockReturnValueOnce(new Promise(() => {}));
    await userEvent.click(addButton());
    await waitFor(() => expect(sentTo()).toContainEqual(["col-plans", false]));
    act(() => leave());
    expect(screen.queryByRole("dialog")).toBeNull();
    // The server may yet store the source in Plans; Drafts holds none.
    expect(staysSaid("Plans")).toBe(0);
    expect(staysSaid("Drafts")).toBe(1);
  });

  it("a place change before Add sends the add says the collection stays, and no add is sent", async () => {
    grantsAt["col-plans"] = [grant(ME, "admin")];
    await openOwn();
    await create("Plans", PLANS);
    await fill();
    await check();
    // The read of the audience Add starts with has not answered when the Library leaves the place.
    let answer = () => {};
    api.listGrants.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = () => resolve({ rows: grantsAt["col-plans"], next_cursor: null });
        }),
    );
    await userEvent.click(addButton());
    await waitFor(() => expect(grantReads("col-plans")).toBe(2));
    act(() => leave());
    expect(staysSaid("Plans")).toBe(1);
    await act(async () => answer());
    expect(sentTo()).toEqual([["col-plans", true]]);
  });

  it("a title that already names a collection selects it with its own audience", async () => {
    await openOwn();
    // The server answers with the collection the title names there: found, not made.
    await create("research", { namespace: "col-research", parent: "", created: false, title: "Research" });
    expect(select()).toHaveTextContent("Research");
    await waitFor(() => expect(described()).toHaveTextContent("You and bob · 2 people granted here"));
    expect(described()).not.toHaveTextContent("Only you");
    // The list's row decides the role: a writer there, the person is offered no shared credential.
    expect(screen.getByRole("radio", { name: "Shared credential" })).toBeDisabled();
    // The dialog made nothing, so nothing is said to stay.
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("stays in Documents"), "info");
  });
});

/** A collection the person administers besides Team library. */
const OPS = entry("col-ops", { title: "Operations" });
const LISTED = { rows: [...ROWS, OPS] };
/** A tracker source of teams with a shared credential: the form that asks about private teams. */
async function trackerTeams() {
  await userEvent.click(await screen.findByRole("radio", { name: "Linear" }));
  await userEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
  await userEvent.click(screen.getByRole("radio", { name: "Teams" }));
  await screen.findByRole("radio", { name: PRIVATE_TEAMS_WORDS.leaveOut });
}
/** That form filled for every reader of the namespace, its statement not yet given. */
async function trackerForNamespace() {
  await trackerTeams();
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "tracker" } });
  fireEvent.change(screen.getByRole("textbox", { name: /^Teams/ }), { target: { value: "ENG" } });
  fireEvent.change(screen.getByLabelText(/^Read-only API key/), { target: { value: "lin_api_example_key" } });
  await userEvent.click(screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.namespace }));
}

describe("member access to a tracker's private teams", () => {
  /** What each place's source list answers for `linear_private_team_members`, or its failure. */
  function lists(answers: Record<string, boolean | Error | Promise<boolean>>) {
    vi.mocked(listKnowledgeSources).mockImplementation(async ({ namespace }) => {
      const answer = await answers[namespace];
      if (answer instanceof Error) throw answer;
      return { enabled: true, sources: [], linear_private_team_members: answer === true };
    });
  }
  const members = () => screen.queryByRole("radio", { name: PRIVATE_TEAMS_WORDS.members });
  const leftOut = () => screen.getByRole("radio", { name: PRIVATE_TEAMS_WORDS.leaveOut });
  /** The pick's reads answered: the select's description is no longer busy. */
  const answered = () => waitFor(() => expect(described()).not.toHaveAttribute("aria-busy"));

  it("is offered where the pick's list offers it, and read again as the pick changes", async () => {
    lists({ "col-team": true, "col-ops": false });
    await openOwn(LISTED);
    await pick("Team library");
    await trackerTeams();
    await userEvent.click(await screen.findByRole("radio", { name: PRIVATE_TEAMS_WORDS.members }));
    expect(members()).toBeChecked();
    expect(await axeViolations(document.body)).toEqual([]);
    // A pick whose list does not offer it takes the option away, and the choice with it.
    await pick("Operations");
    await answered();
    expect(sourceReads("col-ops")).toBe(1);
    expect(members()).toBeNull();
    expect(leftOut()).toBeChecked();
    // Back on Team library its list is read again, and the option is offered unchosen.
    await pick("Team library");
    expect(await screen.findByRole("radio", { name: PRIVATE_TEAMS_WORDS.members })).not.toBeChecked();
    expect(sourceReads("col-team")).toBe(2);
    expect(leftOut()).toBeChecked();
  });

  it("is taken away as the pick changes, before the next pick's list answers", async () => {
    let offer: (offered: boolean) => void = () => {};
    lists({
      "col-team": true,
      "col-ops": new Promise<boolean>((resolve) => {
        offer = resolve;
      }),
    });
    await openOwn(LISTED);
    await pick("Team library");
    await trackerTeams();
    await userEvent.click(await screen.findByRole("radio", { name: PRIVATE_TEAMS_WORDS.members }));
    // Team library's answer does not stand for Operations, whose list has not answered.
    await pick("Operations");
    expect(sourceReads("col-ops")).toBe(1);
    await waitFor(() => expect(leftOut()).toBeChecked());
    expect(members()).toBeNull();
    await act(async () => offer(true));
    expect(await screen.findByRole("radio", { name: PRIVATE_TEAMS_WORDS.members })).not.toBeChecked();
    expect(leftOut()).toBeChecked();
  });

  it("is hidden while the pick's list is read and when that read fails", async () => {
    let offer: (offered: boolean) => void = () => {};
    lists({
      "col-team": new Promise<boolean>((resolve) => {
        offer = resolve;
      }),
      "col-ops": new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
    });
    await openOwn(LISTED);
    await pick("Team library");
    await trackerTeams();
    expect(sourceReads("col-team")).toBe(1);
    expect(members()).toBeNull();
    await act(async () => offer(true));
    expect(await screen.findByRole("radio", { name: PRIVATE_TEAMS_WORDS.members })).toBeInTheDocument();
    // A failed read offers nothing it did not answer.
    await pick("Operations");
    await screen.findByText(/^Couldn't read whether Operations takes document sources:/);
    expect(members()).toBeNull();
    expect(leftOut()).toBeChecked();
  });

  it("follows the list the opening view read for the place the dialog opened from", async () => {
    lists({ "col-ops": false });
    open({
      list: LISTED,
      opened: {
        namespace: "col-team",
        label: "Team library",
        noun: "collection",
        switches: { ...NO_SOURCE_SWITCHES, teamMembers: true },
      },
    });
    await trackerTeams();
    expect(members()).toBeInTheDocument();
    await pick("Operations");
    await answered();
    expect(members()).toBeNull();
    await pick("Team library");
    expect(members()).toBeInTheDocument();
    // The opening view read that place's list: the dialog reads only the other pick's.
    expect(sourceReads("col-team")).toBe(0);
    expect(sourceReads("col-ops")).toBe(1);
  });
});

describe("a statement given for the place picked", () => {
  const CHANGED_AT_ADD = "Who can see Team library changed since the check. Nothing was added: check again.";

  it("a tracker source's statement for every reader of the namespace is given again", async () => {
    open({ list: LISTED });
    await trackerForNamespace();
    await userEvent.click(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION }));
    await checkThere(1);
    expect(bodySent(0)).toMatchObject({ kind_options: { private_teams_attested: true } });
    await pick("Operations");
    await waitFor(() => expect(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION })).not.toBeChecked());
    expect(screen.getByText("Tick the statement under Private teams, or choose another option.")).toBeInTheDocument();
    expect(checkButton()).toBeDisabled();
    // Given again for Operations, it is sent there.
    await userEvent.click(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION }));
    await checkThere(2);
    expect(sentTo()).toEqual([
      ["col-team", true],
      ["col-ops", true],
    ]);
    expect(bodySent(1)).toMatchObject({ kind_options: { private_teams_attested: true } });
  });

  it("a tracker source's statement for every reader of the namespace is given again after Add found other readers", async () => {
    open({ list: LISTED });
    await trackerForNamespace();
    await userEvent.click(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION }));
    await checkThere(1);
    await waitFor(() => expect(addButton()).toBeEnabled());
    grantsAt["col-team"] = [grant(ME, "admin"), grant("mallory")];
    await userEvent.click(addButton());
    await screen.findByText(CHANGED_AT_ADD);
    // The statement was given for the readers the check saw. It keeps Check off, so the
    // person is taken to it.
    const statement = screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION });
    expect(statement).not.toBeChecked();
    await waitFor(() => expect(statement).toHaveFocus());
    expect(screen.getByText("Tick the statement under Private teams, or choose another option.")).toBeInTheDocument();
    expect(checkButton()).toBeDisabled();
    // Given again for the readers just read, it is sent with the next check and the add.
    await userEvent.click(screen.getByRole("checkbox", { name: PRIVATE_TEAMS_ATTESTATION }));
    await checkThere(2);
    expect(bodySent(1)).toMatchObject({ kind_options: { private_teams_attested: true } });
    await userEvent.click(addButton());
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(bodySent(2)).toMatchObject({ dry_run: false, kind_options: { private_teams_attested: true } });
  });

  it.each([GITHUB_ASKED, SLACK_ASKED])(
    "a $kind source's statement is given again after a new check",
    async ({ fill, answer, statement }) => {
      answering(answer);
      open({ list: LISTED });
      fill();
      await checkThere(1);
      await userEvent.click(await screen.findByRole("checkbox", { name: statement }));
      await waitFor(() => expect(addButton()).toBeEnabled());
      await pick("Operations");
      await checkThere(2);
      expect(await screen.findByRole("checkbox", { name: statement })).not.toBeChecked();
      expect(addButton()).toBeDisabled();
      expect(sentTo()).toEqual([
        ["col-team", true],
        ["col-ops", true],
      ]);
    },
  );

  it.each([
    { ...GITHUB_ASKED, again: true, said: "is given again" },
    { ...SLACK_ASKED, again: false, said: "stays, as its notice names the title" },
  ])("after Add found other readers, a $kind source's statement $said", async ({ fill, answer, statement, again }) => {
    answering(answer);
    open({ list: LISTED });
    fill();
    await checkThere(1);
    await userEvent.click(await screen.findByRole("checkbox", { name: statement }));
    await waitFor(() => expect(addButton()).toBeEnabled());
    grantsAt["col-team"] = [grant(ME, "admin"), grant("mallory")];
    await userEvent.click(addButton());
    await screen.findByText(CHANGED_AT_ADD);
    expect(addButton()).toBeDisabled();
    // Neither statement shows before the next check: Check is where the person goes.
    await waitFor(() => expect(checkButton()).toHaveFocus());
    await checkThere(2);
    const box = await screen.findByRole("checkbox", { name: statement });
    if (again) {
      expect(box).not.toBeChecked();
      expect(addButton()).toBeDisabled();
      await userEvent.click(box);
    } else expect(box).toBeChecked();
    await waitFor(() => expect(addButton()).toBeEnabled());
    await userEvent.click(addButton());
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(sentTo()).toEqual([
      ["col-team", true],
      ["col-team", true],
      ["col-team", false],
    ]);
  });
});

describe("a chat source's private channels on the place picked", () => {
  const privateChannels = () => screen.queryByRole("checkbox", { name: SLACK_PRIVATE_WORDS.read });
  // A slack source takes a shared credential alone.
  const slack = async () => userEvent.click(await screen.findByRole("radio", { name: "Slack channels" }));

  // Fails when the Library's add offers no private channels on a restricted pick whose list
  // allows them, or offers them on a pick that is not restricted or whose list does not.
  it("are offered on a restricted pick whose list allows them, and on no other", async () => {
    // Each pick by whether its list allows private channels and how it is classified.
    const places: Record<string, [boolean, "standard" | "restricted"]> = {
      "col-team": [true, "restricted"],
      "col-ops": [false, "standard"],
      "col-legal": [false, "restricted"],
      "col-support": [true, "standard"],
    };
    vi.mocked(listKnowledgeSources).mockImplementation(async ({ namespace }) => ({
      enabled: true,
      sources: [],
      slack_private_channels: places[namespace]?.[0] ?? false,
    }));
    api.getNamespace.mockImplementation(async ({ namespace }: { namespace: string }) => ({
      namespace,
      classification: places[namespace]?.[1] ?? "standard",
    }));
    const classified = (namespace: string) =>
      api.getNamespace.mock.calls.filter(([id]) => (id as { namespace: string }).namespace === namespace).length;
    await openOwn({
      rows: [...LISTED.rows, entry("col-legal", { title: "Legal" }), entry("col-support", { title: "Support" })],
    });
    await pick("Team library");
    await slack();
    await userEvent.click(await screen.findByRole("checkbox", { name: SLACK_PRIVATE_WORDS.read }));
    expect(screen.getByRole("radio", { name: SLACK_PRIVATE_WORDS.namespace("Team library") })).toBeChecked();
    expect(classified("col-team")).toBe(1);
    // Neither: the list's switch is off, so the place is not read.
    await pick("Operations");
    await waitFor(() => expect(sourceReads("col-ops")).toBe(1));
    await waitFor(() => expect(described()).not.toHaveAttribute("aria-busy"));
    expect(privateChannels()).toBeNull();
    // Restricted, but the list's switch is off: still not read, and nothing offered.
    await pick("Legal");
    await waitFor(() => expect(sourceReads("col-legal")).toBe(1));
    await waitFor(() => expect(described()).not.toHaveAttribute("aria-busy"));
    expect(privateChannels()).toBeNull();
    expect(classified("col-ops") + classified("col-legal")).toBe(0);
    // The switch on, but read as standard: the line on restricting it in place of the option.
    await pick("Support");
    expect(await screen.findByText(SLACK_PRIVATE_WORDS.restrict)).toBeInTheDocument();
    expect(classified("col-support")).toBe(1);
    expect(privateChannels()).toBeNull();
  });
});

describe("New collection from an add raised over another dialog", () => {
  // Fails when the create dialog opens a layer below the add it was opened from, under that
  // add's overlay, where nobody sees it while it holds the focus.
  it("is drawn above the add", async () => {
    // As Route customer requests raises the second add: no opening place, one layer up.
    render(<Harness list={{ rows: ROWS }} opened={null} admin={false} layer="confirm" />);
    const add = screen.getByRole("dialog", { name: /^Add a document source/ });
    await userEvent.click(newCollection());
    const create = await screen.findByRole("dialog", { name: "New collection" });
    expect(add).toHaveClass("z-[60]");
    expect(create).toHaveClass("z-[60]");
    // On one layer, the one later in the document is drawn on top.
    expect(add.compareDocumentPosition(create) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(create).toContainElement(document.activeElement as HTMLElement);
  });
});
