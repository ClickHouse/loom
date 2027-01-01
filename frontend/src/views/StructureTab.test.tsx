import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api/structure";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import type { OntologyEntry, OntologyRef } from "../api/structure";
import { urlParam, useStore } from "../lib/state";
import { arriveAt } from "../lib/place";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { NO_STATED_DATE, RECORDED } from "../lib/pastTimeWords";
import { must } from "../test/must";
import { axeViolations } from "../test/axe";
import { StructureTab } from "./StructureTab";

const listMine = vi.hoisted(() => vi.fn());
// The card's read stays in flight: what it was asked is what is checked.
const tuneNamespace = vi.hoisted(() => vi.fn((..._args: unknown[]) => new Promise(() => {})));
/** A listed term with every field at its default. */
const term = vi.hoisted(
  () =>
    (kind: OntologyEntry["kind"], name: string, extra: Partial<OntologyEntry> = {}): OntologyEntry => ({
      kind,
      name,
      status: "accepted",
      description: "",
      cardinality: "",
      created_by: "ana@acme.com",
      updated_at: "2026-11-02T10:00:00Z",
      aliases: [],
      usage_notes: "",
      code_refs: [],
      code_refs_declared: [],
      code_refs_hidden: 0,
      code_refs_unread: false,
      transitive: false,
      rejected: false,
      reserved: false,
      shadowed: false,
      ...extra,
    }),
);
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: (org: string) => listMine(org),
  tuneNamespace: (...args: unknown[]) => tuneNamespace(...args),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../lib/assistantDock", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/assistantDock")>()),
  openAssistantSoon: vi.fn(),
}));
import { openAssistantSoon, useDock } from "../lib/assistantDock";
import { useChat } from "./assistant/chatStore";
import type { Turn } from "./assistant/conversations";
import { confirmAction } from "../components/ConfirmDialog";
import { type ToastAction, toast, toastError, toastErrorLine } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { NotAppliedError } from "../lib/notApplied";
import { saveText } from "../lib/download";
vi.mock("../components/Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastErrorLine: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("../lib/download", () => ({ saveText: vi.fn() }));
vi.mock("../api/structure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/structure")>();
  return {
    ...actual,
    listRecordSchemas: vi.fn(async () => ({
      schemas: [
        {
          schema_id: "s1",
          name: "invoice",
          description: "",
          status: "active",
          fields: [{ name: "number", type: "string", required: true, identity: true }],
        },
        { schema_id: "s2", name: "lead", description: "", status: "proposed", fields: [] },
      ],
    })),
    registerRecordSchema: vi.fn(async () => ({ name: "ticket", status: "active" })),
    decideRecordSchema: vi.fn(async () => ({ status: "active", updated: true })),
    queryRecords: vi.fn(async () => ({
      truncated: false,
      rows: [
        {
          record_id: "r1",
          memory_key: "inv-1",
          record: { number: "A-1" },
          status: "active",
          valid_at: null,
          valid_to: null,
        },
      ],
    })),
    recordHistory: vi.fn(async () => ({ rows: [] })),
    recordConflicts: vi.fn(async () => ({ rows: [] })),
    getProfileSchema: vi.fn(async () => ({ found: false, json_schema: {}, updated_by: "", updated_at: null })),
    setProfileSchema: vi.fn(async () => ({ found: true, json_schema: {}, updated_by: "a", updated_at: null })),
    clearProfileSchema: vi.fn(async () => ({
      found: true,
      json_schema: { type: "object" },
      updated_by: "a",
      updated_at: null,
    })),
    listOntology: vi.fn(async () => ({
      entries: [term("relation_verb", "works_at", { status: "pending", description: "employer", cardinality: "one" })],
      delivery: null,
    })),
    listOntologyNames: vi.fn(async () => []),
    setInherited: vi.fn(),
    ontologyVerbs: vi.fn(async () => ({ verbs: [], truncated: false, stored_forms: {} })),
    exportOntology: vi.fn(),
    listStarters: vi.fn(async () => []),
    planOntology: vi.fn(),
    applyOntology: vi.fn(),
    // The term dialog's line stays in flight: the page's tests read the dialog's fields.
    previewOntologyEntry: vi.fn(() => new Promise(() => {})),
    tryOntology: vi.fn(),
    registerOntologyTerm: vi.fn(async () => ({ registered: true })),
    confirmOntology: vi.fn(),
    listDerivedRules: vi.fn(async () => ({ rules: [], relations: ["fixes", "parent_of"], maxPath: 3 })),
    registerDerivedRule: vi.fn(async () => ({ registered: true })),
    listCategories: vi.fn(async () => [{ category_id: "c1", name: "Billing", description: "", item_count: 4 }]),
    registerCategory: vi.fn(async () => ({ category_id: "c2", embedded: true })),
  };
});

const scope = { org: "acme", namespace: "team" };
/** A list answer of `entries`, from a server that says nothing of delivery. */
const vocabulary = (...entries: OntologyEntry[]) => ({ entries, delivery: null });
function signIn(role: MyNamespaceEntry["role"]) {
  const whoami: WhoAmI = { authenticated: true, subject: "a@x", org: "acme", roles: ["writer"], namespaces: ["team"] };
  useStore.setState({
    whoami,
    myNamespaces: [{ namespace: "team", role, status: "active" } as MyNamespaceEntry],
    identity: { ...scope, agent: "loom-ui" },
  });
}

beforeEach(() => resetNamespaceRoleCache());
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  useChat.setState({ id: null, namespace: null, turns: [] });
  useDock.setState({ working: false });
  window.history.replaceState(null, "", "/");
});

describe("StructureTab", () => {
  it("shows a viewer the schemas, records, ontology and categories, each change unavailable with the role it needs", async () => {
    signIn("viewer");
    render(<StructureTab />);
    expect(await screen.findByText("invoice")).toBeInTheDocument();
    expect(screen.getByText("Billing")).toBeInTheDocument();
    expect(screen.getByText("works_at")).toBeInTheDocument();
    // A term's description shows under its name.
    expect(screen.getByText("employer")).toBeInTheDocument();
    const admin = "Needs admin on team. An admin of it can grant that.";
    const writer = "Needs writer on team. An admin of it can grant that.";
    for (const [name, reason] of [
      ["New schema", admin],
      ["Approve", admin],
      ["Reject", admin],
      ["Save schema", admin],
      ["Accept works_at", admin],
      ["Edit works_at", admin],
      ["Add term", admin],
      ["Draft from code", admin],
      ["Add category", writer],
    ]) {
      const control = await screen.findByRole("button", { name });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(reason);
    }
    // A pending term's Reject is in its row's menu, unavailable with the same reason.
    await userEvent.click(screen.getByRole("button", { name: "Actions for works_at" }));
    const reject = await screen.findByRole("menuitem", { name: "Reject" });
    expect(reject).toHaveAttribute("aria-disabled", "true");
    expect(reject).toHaveAccessibleDescription(admin);
    await userEvent.keyboard("{Escape}");
    // The forms are for whoever can register.
    expect(screen.queryByLabelText("Name")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    await userEvent.click(screen.getByRole("button", { name: "New schema" }));
    expect(api.decideRecordSchema).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: /schema/i })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Records" }));
    const dialog = await screen.findByRole("dialog", { name: "Records of invoice" });
    expect(await within(dialog).findByText("A-1")).toBeInTheDocument();
  });

  it("says why a role not known yet is missing, in place of the role a change needs", async () => {
    const reasonOf = async () =>
      (await screen.findByRole("button", { name: "New schema" })).getAttribute("aria-describedby");
    const describedBy = async (text: string) =>
      waitFor(async () => expect(document.getElementById((await reasonOf()) ?? "")).toHaveTextContent(text));

    // A request to join, waiting.
    signIn("viewer");
    useStore.setState({ myNamespaces: [{ namespace: "team", role: "viewer", status: "pending" } as MyNamespaceEntry] });
    render(<StructureTab />);
    await describedBy("Your request to join team is waiting for an admin.");
    cleanup();

    // list_mine still being read.
    resetNamespaceRoleCache();
    listMine.mockReturnValueOnce(new Promise(() => {}));
    useStore.setState({ myNamespaces: null });
    render(<StructureTab />);
    await describedBy("Your role on this namespace is still loading.");
    cleanup();

    // list_mine could not be read.
    resetNamespaceRoleCache();
    listMine.mockRejectedValueOnce(new Error("down"));
    render(<StructureTab />);
    await describedBy("Couldn't check your access to team.");
    expect(screen.getByRole("button", { name: "New schema" })).toHaveAttribute("aria-disabled", "true");
  });

  it("lets an admin approve a proposed schema, accept a pending term and register a schema", async () => {
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(api.decideRecordSchema).toHaveBeenCalledWith(expect.objectContaining(scope), "lead", "approve"),
    );
    await userEvent.click(screen.getByRole("button", { name: "Accept works_at" }));
    await waitFor(() =>
      // Accepting sends its description and cardinality back, so they are kept.
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        expect.objectContaining({
          kind: "relation_verb",
          name: "works_at",
          description: "employer",
          cardinality: "one",
        }),
        { status: "accepted" },
      ),
    );
    expect(toast).toHaveBeenCalledWith("Accepted works_at.", "ok");
    await userEvent.click(screen.getByRole("button", { name: "New schema" }));
    const dialog = await screen.findByRole("dialog", { name: "New record schema" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "ticket");
    await userEvent.type(within(dialog).getByLabelText("Field 1"), "id");
    await userEvent.click(within(dialog).getByRole("checkbox", { name: "Identity" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await waitFor(() =>
      expect(api.registerRecordSchema).toHaveBeenCalledWith(expect.objectContaining(scope), "ticket", "", [
        { name: "id", type: "string", required: false, identity: true },
      ]),
    );
  });

  it("saves a profile schema only as valid JSON", async () => {
    signIn("admin");
    render(<StructureTab />);
    const field = await screen.findByLabelText("JSON Schema");
    await userEvent.type(field, "{{not json");
    expect(screen.getByText("Not valid JSON")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save schema" })).toBeDisabled();
    await userEvent.clear(field);
    const valid = { type: "object", properties: { timezone: { type: "string", description: "IANA zone" } } };
    await userEvent.click(field);
    await userEvent.paste(JSON.stringify(valid));
    await userEvent.click(screen.getByRole("button", { name: "Save schema" }));
    await waitFor(() => expect(api.setProfileSchema).toHaveBeenCalledWith(expect.objectContaining(scope), valid));
  });

  it("says an empty section's next step to whoever can take it, and only its emptiness to a viewer", async () => {
    // Once per render below: the other tests read the listed rows.
    for (let i = 0; i < 2; i++) {
      vi.mocked(api.listRecordSchemas).mockResolvedValueOnce({ schemas: [] });
      vi.mocked(api.listOntology).mockResolvedValueOnce(vocabulary());
      vi.mocked(api.listCategories).mockResolvedValueOnce([]);
    }
    signIn("admin");
    render(<StructureTab />);
    expect(await screen.findByText("No record schema yet. Add one with New schema.")).toBeInTheDocument();
    // The vocabulary's first-run block offers its ways to start; the empty list says
    // nothing more under the filters.
    const block = must(
      (await screen.findByRole("heading", { name: "team has no terms of its own yet." })).parentElement,
      "the first-run block",
    );
    for (const name of ["Add term", "Add a starter vocabulary", "Apply a file", "Draft from code"])
      await waitFor(() => expect(within(block).getByRole("button", { name })).not.toHaveAttribute("aria-disabled"));
    expect(screen.queryByText("No accepted or pending term.")).toBeNull();
    expect(await screen.findByText("No category yet. Add one below.")).toBeInTheDocument();
    cleanup();
    resetNamespaceRoleCache();
    signIn("viewer");
    render(<StructureTab />);
    expect(await screen.findByText("No record schema yet.")).toBeInTheDocument();
    const seen = must(
      (await screen.findByRole("heading", { name: "team has no terms of its own yet." })).parentElement,
      "the first-run block",
    );
    for (const name of ["Add term", "Draft from code"])
      await waitFor(() => expect(within(seen).getByRole("button", { name })).toHaveAttribute("aria-disabled", "true"));
    // A viewer previews what a starter or a file would change.
    for (const name of ["Preview a starter vocabulary", "Preview a file"])
      expect(within(seen).getByRole("button", { name })).not.toHaveAttribute("aria-disabled");
    expect(await screen.findByText("No category yet.")).toBeInTheDocument();
  });

  it("opens the Assistant on a tune card of code drafts alone, in a conversation about this namespace", async () => {
    signIn("admin");
    // A conversation about another namespace gives way to a new one, kept in History.
    const turn: Turn = { id: "t1", question: "q", answer: "a", state: "done", at: 0 };
    useChat.setState({ id: "c-other", namespace: "other", turns: [turn] });
    render(<StructureTab />);
    const button = await screen.findByRole("button", { name: "Draft from code" });
    await waitFor(() => expect(button).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(button);
    await waitFor(() => expect(openAssistantSoon).toHaveBeenCalledTimes(1));
    const chat = useChat.getState();
    expect(chat.id).not.toBe("c-other");
    expect(chat.namespace).toBe("team");
    expect(chat.turns).toHaveLength(1);
    expect(chat.turns[0].question).toBe("Which terms does this namespace's code define?");
    expect(chat.turns[0].card).toMatchObject({ op: "namespace.tune", args: { sources: ["code"] }, busy: true });
    expect(tuneNamespace).toHaveBeenCalledTimes(1);
    expect(tuneNamespace.mock.calls[0][1]).toMatchObject({ sources: ["code"] });

    // While an answer comes in no card can join the conversation: the button says so.
    useDock.setState({ working: true });
    await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "true"));
    expect(button).toHaveAccessibleDescription("An answer is still coming in.");
    await userEvent.click(button);
    expect(tuneNamespace).toHaveBeenCalledTimes(1);
  });

  it("exports the vocabulary from More, says it in the status line and gives the focus back to More", async () => {
    signIn("viewer");
    vi.mocked(api.exportOntology).mockResolvedValueOnce({
      document: "terms: []\n",
      format: "yaml",
      terms: 2,
      partial: { code_refs_hidden: 1, unreadable: [] },
    });
    render(<StructureTab />);
    const more = await screen.findByRole("button", { name: "More" });
    await userEvent.click(more);
    await userEvent.click(screen.getByRole("menuitem", { name: "Export vocabulary" }));
    const dialog = await screen.findByRole("dialog", { name: "Export vocabulary" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Export" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(api.exportOntology).toHaveBeenCalledWith(expect.objectContaining(scope), {
      format: "yaml",
      withMeta: false,
    });
    expect(saveText).toHaveBeenCalledWith("terms: []\n", "ontology.yaml");
    expect(screen.getByText(/^Exported 2 terms\./)).toHaveTextContent(
      "Exported 2 terms. 1 code ref in a repository you cannot read was left out.",
    );
    await waitFor(() => expect(more).toHaveFocus());
  });

  it("opens Apply file from More, and from the first-run block as a preview for a viewer", async () => {
    signIn("viewer");
    vi.mocked(api.listOntology).mockResolvedValueOnce({ entries: [], delivery: null });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Preview a file" }));
    expect(await screen.findByRole("dialog", { name: "Apply file" })).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "More" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Apply file" }));
    expect(await screen.findByRole("dialog", { name: "Apply file" })).toBeInTheDocument();
  });

  it("opens Add starter vocabulary from More, and from the first-run block as a preview for a viewer", async () => {
    signIn("viewer");
    vi.mocked(api.listOntology).mockResolvedValueOnce({ entries: [], delivery: null });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Preview a starter vocabulary" }));
    expect(await screen.findByRole("dialog", { name: "Add starter vocabulary" })).toBeInTheDocument();
    expect(api.listStarters).toHaveBeenCalledWith("acme");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(screen.getByRole("button", { name: "More" }));
    const items = screen.getAllByRole("menuitem").map((i) => i.textContent);
    expect(items).toEqual(["Add starter vocabulary", "Apply file", "Export vocabulary"]);
    await userEvent.click(screen.getByRole("menuitem", { name: "Add starter vocabulary" }));
    expect(await screen.findByRole("dialog", { name: "Add starter vocabulary" })).toBeInTheDocument();
  });

  // Fails when the focus stays on the first-run block's button, which leaves with the block
  // once the re-read lists the added term.
  it("gives the focus to More after a starter applied from the first-run block", async () => {
    signIn("admin");
    vi.mocked(api.listOntology)
      .mockResolvedValueOnce(vocabulary())
      .mockResolvedValue(vocabulary(term("entity_type", "service", { origin: "namespace" })));
    vi.mocked(api.listStarters).mockResolvedValueOnce([
      {
        name: "engineering",
        version: 1,
        latest: 1,
        title: "Engineering",
        summary: "Services and teams",
        terms: [{ kind: "entity_type", name: "service", description: "", aliases: [], follow: "" }],
      },
    ]);
    const row = { kind: "entity_type" as const, name: "service", action: "add" as const, sha256: "x" };
    const planned = { rows: [row], totals: {}, plan_sha256: "x", expect: [row], version: "engineering@1" };
    vi.mocked(api.planOntology).mockResolvedValue(planned);
    vi.mocked(api.applyOntology).mockResolvedValue({ ...planned, applied: { written: 1, skipped: [] } });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Add a starter vocabulary" }));
    await userEvent.click(await screen.findByRole("radio", { name: /^Engineering/ }));
    await userEvent.click(await screen.findByRole("button", { name: "Add 1 term" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "team has no terms of its own yet." })).toBeNull(),
    );
    expect(screen.getByRole("button", { name: "More" })).toHaveFocus();
  });

  it("accepts a starter's pending terms from the notice, says so and gives the focus to the heading", async () => {
    signIn("admin");
    const pending = (name: string) =>
      term("entity_type", name, { status: "pending", origin: "namespace", source: "starter:engineering@1" });
    vi.mocked(api.listOntology).mockResolvedValue(vocabulary(pending("team"), pending("incident")));
    const doc = {
      format: "loom-ontology/1",
      terms: ["team", "incident"].map((name) => ({ kind: "entity_type", name, status: "pending" })),
    };
    vi.mocked(api.exportOntology).mockResolvedValue({
      document: JSON.stringify(doc),
      format: "json",
      terms: 2,
      partial: { code_refs_hidden: 0, unreadable: [] },
    });
    const planned = { rows: [], totals: {}, plan_sha256: "x", expect: [] };
    vi.mocked(api.planOntology).mockResolvedValue(planned);
    vi.mocked(api.applyOntology).mockResolvedValue({ ...planned, applied: { written: 2, skipped: [] } });
    render(<StructureTab />);
    expect(await screen.findByText("2 terms from engineering@1 are pending.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Accepted 2 terms from engineering@1.", "ok"));
    expect(vi.mocked(api.planOntology).mock.calls[0][1].keepSource).toBe(true);
    await waitFor(() => expect(screen.getByRole("heading", { name: /^Team vocabulary/ })).toHaveFocus());
  });

  // Fails if the file notice or a file-managed term's dialog does not warn that an edit here
  // comes back as a conflict once the file changes the same field, or a row a file set does
  // not say who applied it.
  it("shows the latest applied file, where a file or a starter last set each term and who applied it, and that an edit can conflict", async () => {
    signIn("admin");
    vi.mocked(api.listOntology).mockResolvedValue({
      entries: [
        term("entity_type", "customer", { source: "file:acme/shop:ontology.yaml@3f2a1c9e4b7d9a1b" }),
        term("entity_type", "deal", { source: "file:" }),
        term("entity_type", "lead", { source: "starter:engineering@1" }),
      ],
      delivery: null,
      files: [
        {
          source: "acme/shop:ontology.yaml",
          commit: "3f2a1c9e4b7d9a1b",
          at: "2026-11-02T10:00:00Z",
          by: "ci-bot",
          terms_written: 3,
        },
      ],
    });
    render(<StructureTab />);
    expect(
      await screen.findByText("Applied from acme/shop:ontology.yaml at 3f2a1c9e4b7d by ci-bot"),
    ).toBeInTheDocument();
    expect(screen.getByText("Applied from a file")).toBeInTheDocument();
    expect(screen.getByText("From starter engineering@1")).toBeInTheDocument();
    const note = "An edit here is kept until the file changes the same field; then the next apply reports a conflict.";
    expect(screen.getByText(/^Applied from acme\/shop:ontology\.yaml at 3f2a1c9e4b7d by ci-bot, /)).toHaveTextContent(
      note,
    );
    await userEvent.click(screen.getByRole("button", { name: "Edit customer" }));
    let dialog = await screen.findByRole("dialog", { name: "Entity type customer" });
    expect(within(dialog).getByText(note)).toBeInTheDocument();
    expect(
      within(dialog).getByText("Applied from acme/shop:ontology.yaml at 3f2a1c9e4b7d by ci-bot"),
    ).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // A file applied with no label records no file, so no apply compares with it.
    await userEvent.click(screen.getByRole("button", { name: "Edit deal" }));
    dialog = await screen.findByRole("dialog", { name: "Entity type deal" });
    expect(within(dialog).queryByText(note)).toBeNull();
  });

  it("asks before retiring a parent type and retires it with its subtypes in one apply", async () => {
    signIn("admin");
    const service = term("entity_type", "service");
    const micro = term("entity_type", "microservice", { parent_type: "service" });
    const edge = term("entity_type", "edge_service", { status: "pending", parent_type: "microservice" });
    vi.mocked(api.listOntology).mockResolvedValue({ entries: [service, micro, edge], delivery: null });
    const doc = {
      format: "loom-ontology/1",
      terms: [
        { kind: "entity_type", name: "service" },
        { kind: "entity_type", name: "microservice", parent_type: "service" },
        { kind: "entity_type", name: "edge_service", status: "pending", parent_type: "microservice" },
      ],
    };
    vi.mocked(api.exportOntology).mockResolvedValue({
      document: JSON.stringify(doc),
      format: "json",
      terms: 3,
      partial: { code_refs_hidden: 0, unreadable: [] },
    });
    const planned = { rows: [], totals: {}, plan_sha256: "x", expect: [] };
    vi.mocked(api.planOntology).mockResolvedValue(planned);
    vi.mocked(api.applyOntology).mockResolvedValue({ ...planned, applied: { written: 3, skipped: [] } });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Retire service" }));
    const dialog = await screen.findByRole("dialog", { name: "Retire service?" });
    expect(api.registerOntologyTerm).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Retire service and its 2 subtypes" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Retired service and its 2 subtypes.", "ok"));
    const sent = vi.mocked(api.planOntology).mock.calls[0][1];
    expect(
      JSON.parse(sent.document ?? "").terms.map((t: { name: string; status: string }) => [t.name, t.status]),
    ).toEqual([
      ["service", "retired"],
      ["microservice", "retired"],
      ["edge_service", "retired"],
    ]);
    expect(sent.keepSource).toBe(true);
    expect(vi.mocked(api.applyOntology).mock.calls[0][2]).toEqual([]);
  });

  it("asks what becomes of a parent type's subtypes when its dialog sets it to Retired", async () => {
    signIn("admin");
    const service = term("entity_type", "service");
    const micro = term("entity_type", "microservice", { parent_type: "service" });
    vi.mocked(api.listOntology).mockResolvedValue({ entries: [service, micro], delivery: null });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Edit service" }));
    await userEvent.click(await screen.findByLabelText("Status"));
    const list = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(list).getByText("Retired"));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const dialog = await screen.findByRole("dialog", { name: "Retire service?" });
    expect(within(dialog).getByRole("button", { name: "Retire service and its subtype" })).toBeInTheDocument();
    expect(api.registerOntologyTerm).not.toHaveBeenCalled();
  });

  it("accepts a pending subtype with its pending parent type in one apply", async () => {
    signIn("admin");
    const service = term("entity_type", "service", { status: "pending" });
    const micro = term("entity_type", "microservice", { status: "pending", parent_type: "service" });
    vi.mocked(api.listOntology).mockResolvedValue({ entries: [service, micro], delivery: null });
    vi.mocked(api.exportOntology).mockResolvedValue({
      document: JSON.stringify({
        format: "loom-ontology/1",
        terms: [
          { kind: "entity_type", name: "service", status: "pending" },
          { kind: "entity_type", name: "microservice", status: "pending", parent_type: "service" },
        ],
      }),
      format: "json",
      terms: 2,
      partial: { code_refs_hidden: 0, unreadable: [] },
    });
    const planned = { rows: [], totals: {}, plan_sha256: "x", expect: [] };
    vi.mocked(api.planOntology).mockResolvedValue(planned);
    vi.mocked(api.applyOntology).mockResolvedValue({ ...planned, applied: { written: 2, skipped: [] } });
    render(<StructureTab />);
    const both = await screen.findByRole("button", { name: "Accept service too, the parent type of microservice" });
    expect(both).toHaveTextContent("Accept service too");
    await userEvent.click(both);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Accepted service and microservice.", "ok"));
    expect(vi.mocked(confirmAction).mock.calls.at(-1)?.[0].title).toBe("Accept service and microservice?");
    const sent = vi.mocked(api.planOntology).mock.calls[0][1];
    expect(sent.only).toEqual([
      { kind: "entity_type", name: "service" },
      { kind: "entity_type", name: "microservice" },
    ]);
    expect(JSON.parse(sent.document ?? "").terms.every((t: { status: string }) => t.status === "accepted")).toBe(true);
  });

  // Fails if a namespace's multi-term action whose export failed says the change may have
  // been saved: the export and plan are reads, and only the apply writes.
  const pendingFrom = (name: string, extra: Partial<OntologyEntry> = {}) =>
    term("entity_type", name, { status: "pending", origin: "namespace", source: "starter:engineering@1", ...extra });
  it.each([
    [
      "Accept all",
      [pendingFrom("team"), pendingFrom("incident")],
      async () => userEvent.click(await screen.findByRole("button", { name: "Accept all 2 terms from engineering@1" })),
      "Could not accept the terms from engineering@1",
    ],
    [
      "the parent-type dialog's action",
      [term("entity_type", "service"), term("entity_type", "microservice", { parent_type: "service" })],
      async () => {
        await userEvent.click(await screen.findByRole("button", { name: "Retire service" }));
        const dialog = await screen.findByRole("dialog", { name: "Retire service?" });
        await userEvent.click(within(dialog).getByRole("button", { name: "Retire service and its subtype" }));
      },
      "Couldn't change service",
    ],
    [
      "Accept service too",
      [pendingFrom("service"), pendingFrom("microservice", { parent_type: "service" })],
      async () =>
        userEvent.click(
          await screen.findByRole("button", { name: "Accept service too, the parent type of microservice" }),
        ),
      "Couldn't change microservice",
    ],
  ])("words a failed export of %s as a read", async (_action, entries, press, context) => {
    signIn("admin");
    vi.mocked(api.listOntology).mockResolvedValue({ entries, delivery: null });
    const lost = new TypeError("Failed to fetch");
    vi.mocked(api.exportOntology).mockRejectedValueOnce(lost);
    render(<StructureTab />);
    await press();
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(context, lost, { read: true }));
    expect(toastErrorLine).not.toHaveBeenCalled();
    expect(api.applyOntology).not.toHaveBeenCalled();
  });

  it("lets a writer add a category", async () => {
    signIn("writer");
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name"), "Legal");
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(api.registerCategory).toHaveBeenCalledWith(expect.objectContaining(scope), "Legal", "", "absent"),
    );
  });

  it("says a category of the name was registered and reads the list again", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "category 'Legal' is already registered" }),
    );
    render(<StructureTab />);
    const name = await screen.findByLabelText("Name", { selector: "#category-name" });
    await userEvent.type(name, "Legal");
    await userEvent.type(screen.getByLabelText("Description", { selector: "#category-description" }), "contracts");
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("A category of this name was registered since this list was read.", "info"),
    );
    expect(toastError).not.toHaveBeenCalled();
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(2));
    // What was typed is kept.
    expect(name).toHaveValue("Legal");
    expect(screen.getByLabelText("Description", { selector: "#category-description" })).toHaveValue("contracts");
  });

  it("says an older server did not check", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockResolvedValueOnce({
      category_id: "c3",
      embedded: true,
      ignored_args: ["if_match_sha256"],
    });
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Legal");
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Saved. The server that answered is older and did not check for an existing category.",
        "info",
      ),
    );
  });

  it("says a category already registered with the same description", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockResolvedValueOnce({ category_id: "c3", embedded: true, written: false });
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Legal");
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Already registered with this description: Legal", "info"));
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(2));
  });

  it("opens the prior record a disagreement superseded", async () => {
    signIn("viewer");
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          memory_key: "inv/A-1",
          field_name: "amount",
          prior_value: 10,
          incoming_value: 12,
          prior_record_id: "r-old",
          incoming_record_id: "r-new",
          detected_at: null,
        },
      ],
    });
    vi.mocked(api.recordHistory).mockResolvedValueOnce({
      rows: [
        {
          record_id: "r-old",
          memory_key: "inv/A-1",
          record: { amount: 10 },
          status: "superseded",
          valid_at: null,
          valid_to: null,
        },
      ],
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    await userEvent.click(await screen.findByRole("button", { name: "Prior record of inv/A-1" }));
    await waitFor(() =>
      expect(api.recordHistory).toHaveBeenCalledWith(expect.objectContaining(scope), "r-old", expect.anything()),
    );
    expect(await screen.findByText(/superseded · \{"amount":10\}/)).toBeInTheDocument();
  });

  it("holds Approve while it runs", async () => {
    signIn("admin");
    vi.mocked(api.decideRecordSchema).mockImplementationOnce(() => new Promise(() => {}));
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
  });

  it("does not register a listed category again, since that would blank its description", async () => {
    signIn("writer");
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Billing");
    expect(screen.getAllByText("Already listed").length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: "Add category" })).toBeDisabled();
  });

  it("warns before a new schema replaces one of the same name, and drops a field row", async () => {
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "New schema" }));
    const dialog = await screen.findByRole("dialog", { name: "New record schema" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "invoice");
    expect(within(dialog).getByText("invoice exists: registering replaces its fields.")).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Add a field" }));
    expect(within(dialog).getByLabelText("Field 2")).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Remove field 2" }));
    expect(within(dialog).queryByLabelText("Field 2")).toBeNull();
  });

  it("warns that replacing a schema that declares a link drops the declaration", async () => {
    signIn("admin");
    vi.mocked(api.listRecordSchemas).mockResolvedValueOnce({
      schemas: [
        {
          schema_id: "s3",
          name: "finding",
          description: "",
          status: "active",
          fields: [{ name: "item", type: "string", required: true, identity: true }],
          link: { relation: "suspected_cause", address_field: "item", title_field: null },
        },
      ],
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "New schema" }));
    const dialog = await screen.findByRole("dialog", { name: "New record schema" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "finding");
    expect(
      within(dialog).getByText(
        "finding exists: registering replaces its fields and drops its link (suspected_cause), so new records assert none; links already written stay.",
      ),
    ).toBeInTheDocument();
  });

  it("asks before replacing a profile schema that exists, and refuses JSON that is not an object", async () => {
    signIn("admin");
    vi.mocked(api.getProfileSchema).mockResolvedValueOnce({
      found: true,
      json_schema: { type: "object", properties: {} },
      updated_by: "a",
      updated_at: null,
    });
    render(<StructureTab />);
    const field = await screen.findByLabelText("JSON Schema");
    await userEvent.clear(field);
    await userEvent.click(field);
    await userEvent.paste("[]");
    expect(screen.getByText("Must be a JSON object")).toBeInTheDocument();
    await userEvent.clear(field);
    await userEvent.click(field);
    await userEvent.paste('{"type": "object", "properties": {"a": {"type": "string", "description": "x"}}}');
    await userEvent.click(screen.getByRole("button", { name: "Save schema" }));
    await waitFor(() =>
      expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Replace the profile schema?" })),
    );
  });

  it("holds the other prior records while one is read", async () => {
    signIn("viewer");
    const conflict = (key: string, prior: string) => ({
      memory_key: key,
      field_name: "amount",
      prior_value: 1,
      incoming_value: 2,
      prior_record_id: prior,
      incoming_record_id: `${prior}-new`,
      detected_at: null,
    });
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [conflict("inv/A-1", "r-a"), conflict("inv/B-2", "r-b")],
    });
    vi.mocked(api.recordHistory).mockImplementationOnce(() => new Promise(() => {}));
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    await userEvent.click(await screen.findByRole("button", { name: "Prior record of inv/A-1" }));
    expect(screen.getByRole("button", { name: "Prior record of inv/B-2" })).toBeDisabled();
  });

  it("keeps the records when the disagreements fail, with a Retry of their own", async () => {
    signIn("viewer");
    vi.mocked(api.recordConflicts).mockRejectedValueOnce(new Error("down"));
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const dialog = await screen.findByRole("dialog", { name: "Records of invoice" });
    expect(await within(dialog).findByText("A-1")).toBeInTheDocument();
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          memory_key: "inv/A-1",
          field_name: "amount",
          prior_value: 1,
          incoming_value: 2,
          prior_record_id: "r-a",
          incoming_record_id: "r-a2",
          detected_at: null,
        },
      ],
    });
    await userEvent.click(await within(dialog).findByRole("button", { name: "Retry" }));
    expect(await within(dialog).findByText("inv/A-1")).toBeInTheDocument();
    expect(within(dialog).getByText("A-1")).toBeInTheDocument();
  });

  it("lists records by key in the schema's field order, then keys an older field set left", async () => {
    signIn("viewer");
    vi.mocked(api.queryRecords).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          record_id: "r1",
          memory_key: "inv/1",
          record: { legacy: "x", number: "A-1" },
          status: "active",
          valid_at: null,
          valid_to: null,
        },
      ],
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const table = await screen.findByRole("table", { name: "Records of invoice" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers).toEqual(["Key", "number", "legacy"]);
    expect(within(table).getByText("inv/1")).toBeInTheDocument();
  });

  it("aborts the prior record's read when the dialog closes", async () => {
    signIn("viewer");
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          memory_key: "inv/A-1",
          field_name: "amount",
          prior_value: 1,
          incoming_value: 2,
          prior_record_id: "r-a",
          incoming_record_id: "r-a2",
          detected_at: null,
        },
      ],
    });
    let signal: AbortSignal | undefined;
    vi.mocked(api.recordHistory).mockImplementationOnce((_id, _record, opts) => {
      signal = opts?.signal;
      return new Promise(() => {});
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const dialog = await screen.findByRole("dialog", { name: "Records of invoice" });
    await userEvent.click(await within(dialog).findByRole("button", { name: "Prior record of inv/A-1" }));
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(signal?.aborted).toBe(true));
  });

  it("says when a category was stored but not embedded", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockResolvedValueOnce({ category_id: "c3", embedded: false });
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Legal");
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Added Legal, but category search cannot find it: it could not be indexed",
        "info",
      ),
    );
  });

  it("shows a saved profile schema at once, and an empty panel once one is removed", async () => {
    signIn("admin");
    const saved = { type: "object", properties: { tz: { type: "string", description: "zone" } } };
    vi.mocked(api.getProfileSchema).mockResolvedValueOnce({
      found: true,
      json_schema: { type: "object", properties: {} },
      updated_by: "a",
      updated_at: null,
    });
    vi.mocked(api.setProfileSchema).mockResolvedValueOnce({
      found: true,
      json_schema: saved,
      updated_by: "b",
      updated_at: null,
    });
    render(<StructureTab />);
    const field = await screen.findByLabelText("JSON Schema");
    await userEvent.clear(field);
    await userEvent.click(field);
    await userEvent.paste(JSON.stringify(saved));
    await userEvent.click(screen.getByRole("button", { name: "Save schema" }));
    await waitFor(() => expect(screen.getByText(/Set by b/)).toBeInTheDocument());
    expect((field as HTMLTextAreaElement).value).toBe(JSON.stringify(saved, null, 2));
    expect(api.getProfileSchema).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Remove" })).toBeNull());
    expect(api.clearProfileSchema).toHaveBeenCalledWith(expect.objectContaining(scope));
    expect(api.getProfileSchema).toHaveBeenCalledTimes(1);
    expect((field as HTMLTextAreaElement).value).toBe("");
    expect(screen.queryByText(/Set by/)).toBeNull();
  });

  const THEN = "2030-01-01T09:00:00Z";
  const COVERAGE = {
    clock: "record",
    known_as_of: THEN,
    namespace: "team",
    complete: true,
    gaps: [],
    summary: "Memory as recorded at 2030-01-01T09:00:00Z in team: complete.",
  };

  // Fails if the time chosen is not sent with the query or not kept in the address, if a
  // record of then carries no mark of what happened to it since, or if Today leaves the
  // time in place.
  it("reads the records of a time chosen in the control, keeps it in the address and marks each record", async () => {
    signIn("viewer");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const table = await screen.findByRole("table", { name: "Records of invoice" });
    expect(within(table).queryByRole("columnheader", { name: "Since then" })).toBeNull();
    // With no time chosen there is no Recorded column, and no mark.
    expect(within(table).queryByRole("columnheader", { name: RECORDED })).toBeNull();
    expect(within(table).queryByText(NO_STATED_DATE)).toBeNull();
    expect(vi.mocked(api.queryRecords).mock.lastCall?.[2]).toMatchObject({ known_as_of: null, as_of: null });

    vi.mocked(api.queryRecords).mockResolvedValueOnce({
      truncated: false,
      coverage: COVERAGE,
      rows: [
        {
          record_id: "r0",
          memory_key: "inv-0",
          record: { number: "A-0" },
          status: "active",
          valid_at: null,
          valid_to: null,
          recorded_at: "2029-12-30T10:00:00Z",
          since: "changed",
        },
      ],
    });
    fireEvent.change(screen.getByLabelText("As recorded at"), { target: { value: THEN } });
    fireEvent.click(screen.getByRole("button", { name: "Show" }));

    await waitFor(() =>
      expect(vi.mocked(api.queryRecords).mock.lastCall?.[2]).toMatchObject({ known_as_of: THEN, as_of: null }),
    );
    expect(new URLSearchParams(window.location.search).get("known_as_of")).toBe(THEN);
    await waitFor(() => expect(screen.getByText("inv-0")).toBeInTheDocument());
    const then = screen.getByRole("table", { name: "Records of invoice" });
    expect(within(then).getByRole("columnheader", { name: "Since then" })).toBeInTheDocument();
    expect(within(then).getByText("changed since")).toBeInTheDocument();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);

    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("known_as_of")).toBeNull());
    await waitFor(() => expect(screen.queryByText("changed since")).toBeNull());
  });

  // Fails if a record of then does not say when its version was recorded, or if a record
  // whose period is counted from its first write reads like one that states its date.
  it("with a time chosen the records show when each was recorded, and mark one with no stated date", async () => {
    signIn("viewer");
    window.history.replaceState(null, "", `/?known_as_of=${THEN}&as_of=2029-12-31`);
    const row = (key: string, recordedAt: string, basis: string) => ({
      record_id: `r-${key}`,
      memory_key: key,
      record: { number: key },
      status: "active",
      valid_at: null,
      valid_to: null,
      recorded_at: recordedAt,
      since: "current",
      valid_basis: basis,
    });
    vi.mocked(api.queryRecords).mockResolvedValueOnce({
      truncated: false,
      coverage: COVERAGE,
      rows: [
        row("inv-stated", "2029-12-30T10:00:00Z", "stated"),
        row("inv-counted", "2029-12-29T10:00:00Z", "first_write"),
      ],
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const table = await screen.findByRole("table", { name: "Records of invoice" });
    // Key, Recorded, Since then, then the schema's fields.
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((header) => header.textContent),
    ).toEqual(["Key", RECORDED, "Since then", "number"]);
    const rowOf = (key: string) => must(within(table).getByText(key, { selector: ".font-mono" }).closest("tr"), key);
    const counted = rowOf("inv-counted");
    const stated = rowOf("inv-stated");
    for (const [line, at] of [
      [counted, "2029-12-29T10:00:00Z"],
      [stated, "2029-12-30T10:00:00Z"],
    ] as const) {
      expect(must(line.querySelector("time"), "the recorded time")).toHaveAttribute(
        "datetime",
        new Date(at).toISOString(),
      );
    }
    expect(within(counted).getByText(NO_STATED_DATE)).toBeInTheDocument();
    expect(within(stated).queryByText(NO_STATED_DATE)).toBeNull();
    // On a phone's card the key and the recorded time each take a whole line.
    const cells = counted.querySelectorAll("td");
    for (const cell of [cells[0], cells[1]]) expect(cell.className).toContain("basis-full");
    expect(cells[2].className).not.toContain("basis-full");
  });

  // Fails if today's records, answered by a server that did not read the time, are shown
  // as the records of the time in the address.
  it.each([
    ["no coverage", undefined],
    ["today's coverage", { complete: true, summary: "Searched memory." }],
  ])("shows no record when the answer for a time carries %s", async (_, coverage) => {
    // Every records answer carries a block; a read of today's has no `clock`.
    if (coverage) {
      const row = { record_id: "r1", memory_key: "inv-1", record: { number: "A-1" }, status: "active" };
      vi.mocked(api.queryRecords).mockResolvedValueOnce({
        truncated: false,
        rows: [{ ...row, valid_at: null, valid_to: null }],
        coverage,
      });
    }
    signIn("viewer");
    window.history.replaceState(null, "", "/?known_as_of=" + THEN);
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    expect(await screen.findByText(/its answer carries no coverage/)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Records of invoice" })).toBeNull();
    expect(screen.queryByText("inv-1")).toBeNull();
  });
});

describe("StructureTab team vocabulary", () => {
  const listed = (...entries: OntologyEntry[]) => vi.mocked(api.listOntology).mockResolvedValue(vocabulary(...entries));
  // A list a test sets stays for every read of that test, and goes back to the one term after it.
  beforeEach(() =>
    listed(term("relation_verb", "works_at", { status: "pending", description: "employer", cardinality: "one" })),
  );
  const openButton = (name: string) => screen.findByRole("button", { name: `Edit ${name}` });
  const rowOf = async (name: string) => must((await openButton(name)).closest("li"), `the row of ${name}`);
  const pick = (choice: string) => userEvent.click(screen.getByRole("radio", { name: choice }));
  /** The action a toast with `text` offers. */
  const toastAction = (text: string) => {
    const call = vi.mocked(toast).mock.calls.find((c) => c[0] === text);
    return must(call?.[2]?.action, `the action of the toast "${text}"`);
  };
  /** `run` as a toast's button runs it in the toast viewport: the button holds the focus
   *  while `run` starts, and the toast leaves after. */
  const inToast = (run: () => void) => {
    const viewport = document.body.appendChild(document.createElement("div"));
    viewport.setAttribute("data-toast-viewport", "");
    viewport.appendChild(document.createElement("button")).focus();
    run();
    viewport.remove();
  };
  /** A press of a toast's `action`. */
  const pressInToast = (action: ToastAction) => inToast(action.run);
  /** A press of the Undo of the toast `text`. */
  const pressUndo = (text: string) => pressInToast(toastAction(text));

  it("names the section, says what it is for, and counts its terms", async () => {
    signIn("admin");
    render(<StructureTab />);
    expect(await screen.findByRole("heading", { name: "Team vocabulary" })).toBeInTheDocument();
    const help = screen.getByText(/Definitions \(Review queue › Definitions\)/);
    expect(help).not.toHaveTextContent("applies_to");
    expect(await screen.findByText("1 term")).toBeInTheDocument();
  });

  it("marks the terms agents are told, and offers Try a prompt under the list", async () => {
    listed(
      term("entity_type", "Customer", { usage_notes: "Revenue is in cents.", delivered: true }),
      term("relation_verb", "works_at", { status: "pending", delivered: false }),
    );
    signIn("viewer");
    render(<StructureTab />);
    expect(within(await rowOf("Customer")).getByText("Delivered to agents")).toBeInTheDocument();
    expect(within(await rowOf("works_at")).queryByText("Delivered to agents")).toBeNull();
    expect(screen.getByRole("button", { name: "Try a prompt" })).toHaveAttribute("aria-expanded", "false");
    expect(api.tryOntology).not.toHaveBeenCalled();
  });

  it.each([
    [
      { enabled: false, deliverable: 0, capped: 0 },
      "Delivery to agents is off on this server; an operator turns it on (vocabulary_section_tokens).",
    ],
    [
      { enabled: true, deliverable: 43, capped: 3 },
      "3 terms are past the delivery limit and not delivered; retire some, or ask an operator to raise the limit.",
    ],
    [
      { enabled: true, deliverable: 41, capped: 1 },
      "1 term is past the delivery limit and not delivered; retire some, or ask an operator to raise the limit.",
    ],
  ])("says under the heading what keeps terms from agents (%o)", async (delivery, words) => {
    vi.mocked(api.listOntology).mockResolvedValue({ entries: [term("entity_type", "Customer")], delivery });
    signIn("viewer");
    render(<StructureTab />);
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  it("says nothing of delivery when every deliverable term reaches agents", async () => {
    vi.mocked(api.listOntology).mockResolvedValue({
      entries: [term("entity_type", "Customer", { delivered: true })],
      delivery: { enabled: true, deliverable: 1, capped: 0 },
    });
    signIn("viewer");
    render(<StructureTab />);
    await openButton("Customer");
    expect(screen.queryByText(/delivery limit|Delivery to agents is off/)).toBeNull();
  });

  // Fails if a list from a server before delivery reads as one where no term is delivered.
  it("says nothing of delivery on a list from a server that does not deliver terms", async () => {
    listed(term("entity_type", "Customer", { usage_notes: "Revenue is in cents." }));
    signIn("viewer");
    render(<StructureTab />);
    expect(within(await rowOf("Customer")).queryByText("Delivered to agents")).toBeNull();
    expect(screen.queryByText(/delivery limit|Delivery to agents is off/)).toBeNull();
  });

  it("says an accepted term reaches agents", async () => {
    const accepted = term("relation_verb", "works_at", { usage_notes: "x", delivered: true });
    vi.mocked(api.registerOntologyTerm).mockResolvedValueOnce({ registered: true, entry: accepted });
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Accept works_at" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Accepted works_at. Agents are told it when it comes up.", "ok"),
    );
  });

  // A register's answer does not check the delivery limit: the list's delivered rows do.
  it("says a term that sorts after the last delivered one, while some are past the limit, is not delivered", async () => {
    vi.mocked(api.listOntology).mockResolvedValue({
      entries: [
        term("entity_type", "Customer", { usage_notes: "x", delivered: true }),
        term("relation_verb", "works_at", { status: "pending", usage_notes: "x" }),
        term("relation_verb", "owns", { usage_notes: "x", delivered: false }),
      ],
      delivery: { enabled: true, deliverable: 2, capped: 1 },
    });
    const told = (e: OntologyEntry) => ({ registered: true, entry: { ...e, delivered: true } });
    vi.mocked(api.registerOntologyTerm)
      .mockResolvedValueOnce(told(term("relation_verb", "works_at", { usage_notes: "x" })))
      .mockResolvedValueOnce(told(term("relation_verb", "owns", { usage_notes: "y" })));
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Accept works_at" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Accepted works_at.", "ok"));
    await userEvent.click(await openButton("owns"));
    const dialog = await screen.findByRole("dialog", { name: "Relation owns" });
    fireEvent.change(within(dialog).getByLabelText("Usage notes"), { target: { value: "y" } });
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Saved owns. Not delivered to agents: it is past the delivery limit.", "ok"),
    );
  });

  it("finds a term by its name or an alias, case, -, _ and spaces aside, and says when none matches", async () => {
    listed(term("entity_type", "Customer", { aliases: ["account-holder"] }), term("relation_verb", "works_at"));
    signIn("viewer");
    render(<StructureTab />);
    await openButton("works_at");
    const find = screen.getByLabelText("Find a term");
    await userEvent.type(find, "Works At");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull());
    expect(screen.getByRole("button", { name: "Edit works_at" })).toBeInTheDocument();
    await userEvent.clear(find);
    await userEvent.type(find, "account holder");
    expect(await openButton("Customer")).toBeInTheDocument();
    // The alias Find matched shows on the row.
    expect(within(await rowOf("Customer")).getByText("Aliases: account-holder")).toBeInTheDocument();
    await userEvent.clear(find);
    await userEvent.type(find, "vendor");
    await waitFor(() =>
      expect(screen.getAllByRole("status").some((s) => s.textContent === "No term matches vendor.")).toBe(true),
    );
  });

  it("lists each entity type under its parent type, pending roots first, named with its parent type", async () => {
    listed(
      term("entity_type", "microservice", { parent_type: "service" }),
      term("entity_type", "service"),
      term("entity_type", "worker", { status: "pending", parent_type: "microservice" }),
      term("entity_type", "draft", { status: "pending" }),
    );
    signIn("admin");
    render(<StructureTab />);
    await openButton("draft");
    const named = screen
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? "")
      .filter((label) => label.startsWith("Edit "));
    expect(named).toEqual([
      "Edit draft",
      "Edit service",
      "Edit microservice, a kind of service",
      "Edit worker, a kind of microservice",
    ]);
    // Each subtype is indented by the parent types above it among the rows.
    const indents = await Promise.all(
      ["service", "microservice, a kind of service", "worker, a kind of microservice"].map(async (name) =>
        (await rowOf(name)).style.getPropertyValue("--depth"),
      ),
    );
    expect(indents).toEqual(["", "1", "2"]);
  });

  it("lists retired and rejected terms under their own filter, which the address keeps", async () => {
    listed(
      term("relation_verb", "works_at", { status: "pending" }),
      term("relation_verb", "backport_of", { status: "tombstoned", origin: "namespace" }),
    );
    signIn("admin");
    render(<StructureTab />);
    await openButton("works_at");
    expect(screen.queryByRole("button", { name: "Edit backport_of" })).toBeNull();
    await pick("Retired, rejected and hidden");
    expect(await openButton("backport_of")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit works_at" })).toBeNull();
    expect(window.location.search).toBe("?filter=retired");
    cleanup();
    // A reload keeps the filter.
    render(<StructureTab />);
    expect(await openButton("backport_of")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Retired, rejected and hidden" })).toBeChecked();
    await pick("Accepted and pending");
    expect(await openButton("works_at")).toBeInTheDocument();
    expect(window.location.search).toBe("");
  });

  it("lists terms by origin, which the address keeps, and says when an origin lists none", async () => {
    const seed = (name: string, extra: Partial<OntologyEntry> = {}) =>
      term("relation_verb", name, { origin: "seed", sha256: "absent", ...extra });
    listed(term("relation_verb", "works_at", { origin: "namespace" }), seed("caused_by"));
    signIn("admin");
    render(<StructureTab />);
    const origin = await screen.findByLabelText("Origin");
    expect(origin).toHaveTextContent("All");
    await openButton("caused_by");
    await userEvent.click(origin);
    await userEvent.click(within(screen.getByRole("dialog")).getByText("From the seed"));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Edit works_at" })).toBeNull());
    expect(await openButton("caused_by")).toBeInTheDocument();
    expect(window.location.search).toBe("?origin=seed");
    cleanup();
    // A reload keeps it; Set in team lists the namespace's own terms alone.
    render(<StructureTab />);
    expect(await screen.findByLabelText("Origin")).toHaveTextContent("From the seed");
    await openButton("caused_by");
    await userEvent.click(screen.getByLabelText("Origin"));
    await userEvent.click(within(screen.getByRole("dialog")).getByText("Set in team"));
    expect(await openButton("works_at")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit caused_by" })).toBeNull();
    expect(window.location.search).toBe("?origin=namespace");
    cleanup();
    // Each origin says when it lists nothing under Accepted and pending.
    listed(term("relation_verb", "works_at", { status: "tombstoned", origin: "namespace" }), seed("caused_by"));
    render(<StructureTab />);
    expect(await screen.findByText("No term set in team.")).toBeInTheDocument();
    cleanup();
    listed(term("relation_verb", "works_at", { origin: "namespace" }), seed("caused_by", { status: "tombstoned" }));
    window.history.replaceState(null, "", "/?origin=seed");
    render(<StructureTab />);
    expect(await screen.findByText("No term from the seed.")).toBeInTheDocument();
    cleanup();
    listed(term("relation_verb", "works_at", { status: "tombstoned" }));
    window.history.replaceState(null, "", "/");
    render(<StructureTab />);
    expect(await screen.findByText("No accepted or pending term.")).toBeInTheDocument();
  });

  // Fails if the block keys on an empty list, which no namespace has once the seed relations
  // are listed, or stays once the namespace sets anything.
  it("shows the first-run block above the seed relations until the namespace sets a term", async () => {
    const seeds = [
      "references",
      "duplicate_of",
      "parent_of",
      "blocks",
      "fixes",
      "reverts",
      "backport_of",
      "caused_by",
      "mentions",
      "member_of",
      "moved_to",
    ].map((name) => term("relation_verb", name, { origin: "seed", sha256: "absent" }));
    listed(...seeds);
    signIn("admin");
    render(<StructureTab />);
    const heading = await screen.findByRole("heading", { name: "team has no terms of its own yet." });
    expect(await screen.findByText("11 terms")).toBeInTheDocument();
    const list = screen.getByRole("list", { name: "Team vocabulary" });
    // above the rows, and outside the status line
    expect(heading.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByRole("status")).not.toContainElement(heading);
    for (const set of [
      [...seeds, term("entity_type", "Customer", { origin: "namespace" })],
      [{ ...seeds[0], status: "tombstoned" as const, hidden: true, sha256: "a".repeat(64) }, ...seeds.slice(1)],
    ]) {
      cleanup();
      listed(...set);
      render(<StructureTab />);
      await openButton("blocks");
      expect(screen.queryByRole("heading", { name: "team has no terms of its own yet." })).toBeNull();
    }
  });

  it("says the retired filter is empty", async () => {
    signIn("admin");
    render(<StructureTab />);
    await openButton("works_at");
    await pick("Retired, rejected and hidden");
    expect(await screen.findByText("No retired, rejected or hidden term.")).toBeInTheDocument();
  });

  it("is one tab stop, drawn 50 rows at a time with the total", async () => {
    listed(...Array.from({ length: 60 }, (_, i) => term("entity_type", `T${String(i).padStart(2, "0")}`)));
    signIn("admin");
    render(<StructureTab />);
    expect(await screen.findByText("50 of 60 terms")).toBeInTheDocument();
    expect(await openButton("T00")).toHaveAttribute("tabindex", "0");
    expect(await openButton("T01")).toHaveAttribute("tabindex", "-1");
    expect(screen.queryByRole("button", { name: "Edit T50" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show 10 more" }));
    expect(await openButton("T59")).toBeInTheDocument();
    expect(screen.getByText("60 terms")).toBeInTheDocument();
  });

  it("shows a term's notes, aliases and code refs in full, the refs as text, a repository named twice by its id", async () => {
    listed(
      term("entity_type", "Customer", {
        usage_notes: "Revenue is in cents.",
        code_refs: ["acme/app:src/a.py#Customer", "acme/app:src/b.py", "acme/web:src/c.ts"],
        code_refs_declared: ["0a1b2c3d4e:src/a.py#Customer", "9f8e7d6c5b:src/b.py", "1234567890:src/c.ts"],
        code_refs_hidden: 2,
      }),
    );
    signIn("viewer");
    render(<StructureTab />);
    const row = await rowOf("Customer");
    expect(within(row).getByText("Revenue is in cents.")).toBeInTheDocument();
    const refs = within(within(row).getByRole("list", { name: "Code refs" })).getAllByRole("listitem");
    expect(refs.map((r) => r.textContent)).toEqual([
      "acme/app (repo:0a1b2c3d4e)·src/a.py·Customer",
      "acme/app (repo:9f8e7d6c5b)·src/b.py",
      "acme/web·src/c.ts",
    ]);
    // A chip is text, never a tab stop.
    for (const r of refs) expect(r.querySelector("a, button, [tabindex]")).toBeNull();
    expect(within(row).getByText("+2 in repositories you cannot read")).toBeInTheDocument();
  });

  // Fails if two chips share a React key: one path in two repositories of one owner/name
  // has one shown form.
  it("draws one chip for each ref to one path in two repositories of one owner/name", async () => {
    listed(
      term("entity_type", "Customer", {
        code_refs: ["acme/app:src/a.py", "acme/app:src/a.py"],
        code_refs_declared: ["0a1b2c3d4e:src/a.py", "9f8e7d6c5b:src/a.py"],
      }),
    );
    const logged = vi.spyOn(console, "error");
    try {
      signIn("viewer");
      render(<StructureTab />);
      const row = await rowOf("Customer");
      const refs = within(within(row).getByRole("list", { name: "Code refs" })).getAllByRole("listitem");
      expect(refs.map((r) => r.textContent)).toEqual([
        "acme/app (repo:0a1b2c3d4e)·src/a.py",
        "acme/app (repo:9f8e7d6c5b)·src/a.py",
      ]);
      expect(logged.mock.calls.filter((call) => String(call[0]).includes("same key"))).toEqual([]);
    } finally {
      logged.mockRestore();
    }
  });

  it("retires an accepted term with an Undo that sends its status back", async () => {
    const customer = term("entity_type", "Customer");
    listed(customer);
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Retire Customer" }));
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(expect.objectContaining(scope), customer, {
        status: "tombstoned",
      }),
    );
    const undo = toastAction("Retired Customer.");
    expect(undo.label).toBe("Undo");
    undo.run();
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenLastCalledWith(expect.objectContaining(scope), customer, {
        status: "accepted",
      }),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored Customer.", "ok"));
  });

  // Fails if Undo sends the entry of the moment Retire was pressed: the register replaces the
  // description and cardinality with what it is sent, so an edit made since would be undone.
  it("undoes a retire over the term as the list last read it, changing only its status", async () => {
    listed(term("entity_type", "Customer", { description: "A paying account." }));
    signIn("admin");
    render(<StructureTab />);
    const retire = await screen.findByRole("button", { name: "Retire Customer" });
    const edited = term("entity_type", "Customer", { status: "tombstoned", description: "Pays monthly." });
    listed(edited);
    await userEvent.click(retire);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull());
    toastAction("Retired Customer.").run();
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenLastCalledWith(expect.objectContaining(scope), edited, {
        status: "accepted",
      }),
    );
  });

  // Fails if a row action or its Undo lands over a change made since the list was read, or
  // is said as a failure with no way on.
  it("says who changed a term a row action or its Undo was refused over, and reads the list again", async () => {
    const customer = term("entity_type", "Customer", { sha256: "a".repeat(64) });
    listed(customer);
    signIn("admin");
    const moved = new ApiError({
      status: 409,
      code: "PRECONDITION_FAILED",
      message: "Customer changed since it was read",
      detail: {
        reason: "ontology_entry_moved",
        current_sha256: "c".repeat(64),
        changed_by: "ann@acme.com",
        changed_at: new Date(Date.now() - 3 * 60_000 - 5_000).toISOString(),
      },
    });
    vi.mocked(api.registerOntologyTerm).mockRejectedValueOnce(moved);
    render(<StructureTab />);
    const retire = await screen.findByRole("button", { name: "Retire Customer" });
    const reads = vi.mocked(api.listOntology).mock.calls.length;
    await userEvent.click(retire);
    const said = "ann@acme.com changed Customer 3m ago, after this list was read; try again on the updated row.";
    await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "info"));
    expect(api.registerOntologyTerm).toHaveBeenCalledWith(expect.objectContaining(scope), customer, {
      status: "tombstoned",
    });
    await waitFor(() => expect(vi.mocked(api.listOntology).mock.calls.length).toBeGreaterThan(reads));
    expect(toastError).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Retire Customer" })).toHaveFocus();
    // The retry lands, and its Undo goes only over the term as the retire left it.
    vi.mocked(api.registerOntologyTerm)
      .mockResolvedValueOnce({ registered: true, sha256: "b".repeat(64) })
      .mockRejectedValueOnce(moved);
    await userEvent.click(screen.getByRole("button", { name: "Retire Customer" }));
    toastAction("Retired Customer.").run();
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenLastCalledWith(
        expect.objectContaining(scope),
        expect.objectContaining({ name: "Customer", sha256: "b".repeat(64) }),
        { status: "accepted" },
      ),
    );
    await waitFor(() => expect(vi.mocked(toast).mock.calls.filter((c) => c[0] === said)).toHaveLength(2));
    expect(toastError).not.toHaveBeenCalled();
  });

  // Fails if a refused Undo leaves the focus on the page's body: its opener, the toast, left
  // as it ran, and the retired row is not drawn to take it. Any refusal moves the focus, not
  // the 409 alone.
  const moved = new ApiError({
    status: 409,
    code: "PRECONDITION_FAILED",
    message: "Customer changed since it was read",
    detail: { reason: "ontology_entry_moved", changed_by: "ann@acme.com", changed_at: "" },
  });
  const broken = new ApiError({ status: 500, code: "INTERNAL", message: "boom" });
  it.each([
    [
      "as moved",
      moved,
      () => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^ann@acme.com changed Customer/), "info"),
    ],
    // A write that failed this way may have saved; its Retry, sent over the same term, writes
    // nothing twice.
    [
      "by a server error",
      broken,
      () =>
        expect(toastError).toHaveBeenCalledWith(
          "Couldn't change Customer",
          broken,
          expect.objectContaining({ action: expect.objectContaining({ label: "Retry" }) }),
        ),
    ],
  ])("gives the focus of an Undo refused %s to the row drawn where the retired row was", async (_, refused, said) => {
    const customer = term("entity_type", "Customer", { sha256: "a".repeat(64) });
    const order = term("entity_type", "Order");
    listed(customer, order);
    signIn("admin");
    vi.mocked(api.registerOntologyTerm)
      .mockResolvedValueOnce({ registered: true, sha256: "b".repeat(64) })
      .mockRejectedValueOnce(refused);
    render(<StructureTab />);
    const retire = await screen.findByRole("button", { name: "Retire Customer" });
    listed({ ...customer, status: "tombstoned", sha256: "c".repeat(64) }, order);
    await userEvent.click(retire);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull());
    // The toast leaves as its Undo runs.
    (document.activeElement as HTMLElement | null)?.blur();
    toastAction("Retired Customer.").run();
    await waitFor(said);
    expect(screen.getByRole("button", { name: "Edit Order" })).toHaveFocus();
  });

  // Fails if an Undo that went through leaves the focus on the page's body: its opener, the
  // toast, left as it ran, and only the read after it draws the restored row. A focus the
  // person moved elsewhere meanwhile stays there.
  it.each([
    ["on the page's body", null, "Actions for Customer"],
    ["on Find", "Find a term", "Find a term"],
  ])("gives the focus of a retire's Undo, when %s, to the restored row's menu button", async (_, at, focused) => {
    const customer = term("entity_type", "Customer");
    const order = term("entity_type", "Order");
    listed(customer, order);
    signIn("admin");
    render(<StructureTab />);
    const retire = await screen.findByRole("button", { name: "Retire Customer" });
    listed({ ...customer, status: "tombstoned" }, order);
    await userEvent.click(retire);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull());
    // The toast leaves as its Undo runs.
    if (at) screen.getByLabelText(at).focus();
    else (document.activeElement as HTMLElement | null)?.blur();
    listed(customer, order);
    toastAction("Retired Customer.").run();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored Customer.", "ok"));
    await screen.findByRole("button", { name: "Edit Customer" });
    const target = at ? screen.getByLabelText(focused) : screen.getByRole("button", { name: focused });
    expect(target).toHaveFocus();
    // Given back as a closing menu gives it: no tooltip covers the row's inline action.
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  // Fails if a retire that wrote nothing, because another change had already retired the
  // term, offers an Undo: that Undo would restore the term over the other change.
  it("says a row action the term already stood as changed nothing, with no Undo", async () => {
    const customer = term("entity_type", "Customer", { sha256: "a".repeat(64) });
    listed(customer);
    signIn("admin");
    vi.mocked(api.registerOntologyTerm).mockResolvedValueOnce({
      registered: true,
      sha256: "b".repeat(64),
      written: false,
    });
    render(<StructureTab />);
    const reads = vi.mocked(api.listOntology).mock.calls.length;
    await userEvent.click(await screen.findByRole("button", { name: "Retire Customer" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Customer is already stored this way; nothing changed.", "info"),
    );
    expect(vi.mocked(toast).mock.calls.filter((c) => c[2] !== undefined)).toEqual([]);
    expect(api.registerOntologyTerm).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(vi.mocked(api.listOntology).mock.calls.length).toBeGreaterThan(reads));
  });

  // A pending term accepted before is retired by a Reject, not rejected: the toast and the
  // row follow the answer.
  it.each([
    ["never accepted", true, "Rejected", "Restore as pending: works_at"],
    ["accepted before", false, "Retired", "Restore works_at"],
  ])(
    "rejects a pending term %s as the answer says, with an Undo back to pending",
    async (_, rejected, word, restore) => {
      const gone = term("relation_verb", "works_at", { status: "tombstoned", rejected });
      vi.mocked(api.registerOntologyTerm).mockResolvedValueOnce({ registered: true, entry: gone });
      signIn("admin");
      render(<StructureTab />);
      const row = await rowOf("works_at");
      expect(within(row).getByText("Pending")).toBeInTheDocument();
      expect(within(row).queryByRole("button", { name: "Retire works_at" })).toBeNull();
      expect(within(row).getByRole("button", { name: "Accept works_at" })).toBeInTheDocument();
      listed(gone);
      await userEvent.click(within(row).getByRole("button", { name: "Actions for works_at" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Reject" }));
      await waitFor(() =>
        expect(api.registerOntologyTerm).toHaveBeenCalledWith(
          expect.objectContaining(scope),
          expect.objectContaining({ name: "works_at", status: "pending" }),
          { status: "tombstoned" },
        ),
      );
      await waitFor(() => expect(toast).toHaveBeenCalledWith(`${word} works_at.`, "ok", expect.anything()));
      await pick("Retired, rejected and hidden");
      const after = await rowOf("works_at");
      expect(within(after).getByText(word)).toBeInTheDocument();
      expect(within(after).getByRole("button", { name: restore })).toBeInTheDocument();
      toastAction(`${word} works_at.`).run();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("Restored works_at as pending; accept it to use it.", "ok"),
      );
    },
  );

  it("changes another row's status while one row's write runs, and ignores a second press of that row", async () => {
    listed(term("entity_type", "Alpha"), term("entity_type", "Beta"));
    let finish = () => {};
    vi.mocked(api.registerOntologyTerm).mockImplementationOnce(
      () => new Promise((resolve) => (finish = () => resolve({ registered: true }))),
    );
    signIn("admin");
    render(<StructureTab />);
    const alpha = await screen.findByRole("button", { name: "Retire Alpha" });
    await userEvent.click(alpha);
    expect(alpha).toHaveAttribute("aria-busy", "true");
    await userEvent.click(alpha);
    const beta = screen.getByRole("button", { name: "Retire Beta" });
    expect(beta).not.toHaveAttribute("aria-busy");
    await userEvent.click(beta);
    await waitFor(() => expect(api.registerOntologyTerm).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.registerOntologyTerm).mock.calls.map((c) => c[1].name)).toEqual(["Alpha", "Beta"]);
    finish();
    await waitFor(() => expect(alpha).not.toHaveAttribute("aria-busy"));
  });

  // Fails if the server's words, which name the setting an operator raises, reach the toast.
  it("says a restore past the namespace's live terms in the dashboard's words", async () => {
    vi.mocked(api.registerOntologyTerm).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        message: "Not saved: … (namespace_ontology_entries_max) …",
        detail: { reason: "ontology_entries_max", count: 5000, limit: 5000 },
      }),
    );
    listed(term("entity_type", "Old", { status: "tombstoned" }));
    signIn("admin");
    render(<StructureTab />);
    await pick("Retired, rejected and hidden");
    await userEvent.click(within(await rowOf("Old")).getByRole("button", { name: "Restore Old" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        `${scope.namespace} holds 5,000 live terms, the limit; retire terms first, or ask an operator to raise the limit.`,
        "info",
      ),
    );
    expect(toastError).not.toHaveBeenCalled();
  });

  it("restores a retired term as accepted and a rejected one as pending, with no dialog", async () => {
    listed(
      term("entity_type", "Old", { status: "tombstoned" }),
      term("entity_type", "Never", { status: "tombstoned", rejected: true }),
    );
    signIn("admin");
    render(<StructureTab />);
    await pick("Retired, rejected and hidden");
    const retired = await rowOf("Old");
    expect(within(retired).getByText("Retired")).toBeInTheDocument();
    await userEvent.click(within(retired).getByRole("button", { name: "Restore Old" }));
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        expect.objectContaining({ name: "Old" }),
        { status: "accepted" },
      ),
    );
    expect(toast).toHaveBeenCalledWith("Restored Old.", "ok");
    const rejected = await rowOf("Never");
    expect(within(rejected).getByText("Rejected")).toBeInTheDocument();
    await userEvent.click(within(rejected).getByRole("button", { name: "Restore as pending: Never" }));
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        expect.objectContaining({ name: "Never" }),
        { status: "pending" },
      ),
    );
    expect(toast).toHaveBeenCalledWith("Restored Never as pending; accept it to use it.", "ok");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("moves the focus to the next row, else the one before, else the heading, as rows leave", async () => {
    const [a, b, c] = ["Alpha", "Beta", "Gamma"].map((n) => term("entity_type", n));
    vi.mocked(api.listOntology)
      .mockResolvedValueOnce(vocabulary(a, b, c))
      .mockResolvedValueOnce(vocabulary(b, c))
      .mockResolvedValueOnce(vocabulary(b))
      .mockResolvedValueOnce(vocabulary());
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Retire Alpha" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Edit Beta" })).toHaveFocus());
    await userEvent.click(screen.getByRole("button", { name: "Retire Gamma" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Edit Beta" })).toHaveFocus());
    await userEvent.click(screen.getByRole("button", { name: "Retire Beta" }));
    await waitFor(() => expect(screen.getByRole("heading", { name: "Team vocabulary" })).toHaveFocus());
  });

  it("adds a term in the dialog, whose Kind select names every kind, and reads the list again", async () => {
    signIn("admin");
    render(<StructureTab />);
    await openButton("works_at");
    await userEvent.click(screen.getByRole("button", { name: "Add term" }));
    const dialog = await screen.findByRole("dialog", { name: "Add term" });
    await userEvent.click(within(dialog).getByLabelText("Kind"));
    const kinds = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    for (const word of ["Entity type", "Relation", "Attribute"])
      expect(within(kinds).getByText(word)).toBeInTheDocument();
    await userEvent.click(within(kinds).getByText("Attribute"));
    await userEvent.type(within(dialog).getByLabelText("Name"), "employer");
    const reads = vi.mocked(api.listOntology).mock.calls.length;
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        expect.objectContaining({ kind: "attribute", name: "employer" }),
        { description: "", cardinality: "", status: "accepted" },
      ),
    );
    await waitFor(() => expect(api.listOntology).toHaveBeenCalledTimes(reads + 1));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add term" })).toBeNull());
  });

  it("opens the term a new name belongs to: an accepted one in its dialog, a retired one at its Restore", async () => {
    listed(term("entity_type", "Customer"), term("entity_type", "Old", { status: "tombstoned" }));
    signIn("admin");
    render(<StructureTab />);
    await openButton("Customer");
    await userEvent.click(screen.getByRole("button", { name: "Add term" }));
    let dialog = await screen.findByRole("dialog", { name: "Add term" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "Customer");
    await userEvent.click(within(dialog).getByRole("button", { name: "Open Customer" }));
    dialog = await screen.findByRole("dialog", { name: "Entity type Customer" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await userEvent.click(screen.getByRole("button", { name: "Add term" }));
    dialog = await screen.findByRole("dialog", { name: "Add term" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "Old");
    await userEvent.click(within(dialog).getByRole("button", { name: "Open Old" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Restore Old" })).toHaveFocus());
    expect(screen.getByRole("radio", { name: "Retired, rejected and hidden" })).toBeChecked();
  });

  it("opens a term the Origin hides under All", async () => {
    listed(
      term("entity_type", "Customer", { origin: "namespace" }),
      term("relation_verb", "blocks", { origin: "seed", sha256: "absent" }),
    );
    window.history.replaceState(null, "", "/?origin=seed");
    signIn("admin");
    render(<StructureTab />);
    await openButton("blocks");
    expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Add term" }));
    const dialog = await screen.findByRole("dialog", { name: "Add term" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "Customer");
    await userEvent.click(within(dialog).getByRole("button", { name: "Open Customer" }));
    expect(await screen.findByRole("dialog", { name: "Entity type Customer" })).toBeInTheDocument();
    expect(screen.getByLabelText("Origin")).toHaveTextContent("All");
    expect(window.location.search).toBe("");
  });

  // Fails if Reload draws the row from the list as first read: a term retired since is not
  // listed under Retired, so the focus falls to the heading.
  it("reloads a term retired after the list was read at its Restore, and reads the list again", async () => {
    const customer = term("entity_type", "Customer", { sha256: "a".repeat(64) });
    const retired = { ...customer, status: "tombstoned" as const, sha256: "b".repeat(64) };
    listed(customer);
    vi.mocked(api.registerOntologyTerm).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "Customer changed since it was read",
        detail: {
          reason: "ontology_entry_moved",
          current_sha256: retired.sha256,
          changed_by: "ann@acme.com",
          changed_at: new Date(Date.now() - 60_000).toISOString(),
        },
      }),
    );
    vi.mocked(api.listOntologyNames).mockResolvedValueOnce([retired]);
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await openButton("Customer"));
    const dialog = await screen.findByRole("dialog", { name: "Entity type Customer" });
    await userEvent.type(within(dialog).getByLabelText("Description"), "A paying account.");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    const reload = await within(dialog).findByRole("button", { name: "Reload" });
    await waitFor(() => expect(reload).toBeEnabled());
    // The list read again answers only once the row has taken the focus.
    let reread: (list: ReturnType<typeof vocabulary>) => void = () => {};
    vi.mocked(api.listOntology).mockReturnValueOnce(new Promise((resolve) => (reread = resolve)));
    const reads = vi.mocked(api.listOntology).mock.calls.length;
    await userEvent.click(reload);
    // The row is drawn as the dialog read it.
    await waitFor(() => expect(screen.getByRole("button", { name: "Restore Customer" })).toHaveFocus());
    expect(screen.getByRole("radio", { name: "Retired, rejected and hidden" })).toBeChecked();
    expect(api.listOntology).toHaveBeenCalledTimes(reads + 1);
    // The list read again keeps the row, and the focus on it.
    reread(vocabulary(retired, term("entity_type", "Old", { status: "tombstoned" })));
    expect(await screen.findByRole("button", { name: "Restore Old" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Restore Customer" })).toHaveFocus();
  });

  // Fails if the accepted term's row is not drawn when the dialog closes: its dialog opens
  // with no opener, and the focus is lost when it closes. A Find that matches it stays.
  it.each([
    ["under the Retired, rejected and hidden filter", "/?filter=retired", "", "1 term", ""],
    ["under that filter with a Find that matches it", "/?filter=retired", "Cust", "No term matches Cust.", "Cust"],
    ["with a Find that hides it", "/", "Old", "No term matches Old.", ""],
  ])("opens an accepted term a new name belongs to %s at its row", async (_, address, findText, shown, findAfter) => {
    listed(term("entity_type", "Customer"), term("entity_type", "Old", { status: "tombstoned" }));
    window.history.replaceState(null, "", address);
    signIn("admin");
    render(<StructureTab />);
    if (findText) await userEvent.type(screen.getByLabelText("Find a term"), findText);
    expect(await screen.findByText(shown)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Add term" }));
    let dialog = await screen.findByRole("dialog", { name: "Add term" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "Customer");
    await userEvent.click(within(dialog).getByRole("button", { name: "Open Customer" }));
    dialog = await screen.findByRole("dialog", { name: "Entity type Customer" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "Edit Customer" })).toHaveFocus();
    expect(screen.getByRole("radio", { name: "Accepted and pending" })).toBeChecked();
    expect(screen.getByLabelText("Find a term")).toHaveValue(findAfter);
  });

  it("marks a seed relation, with its inverse and last change, and edits one in its dialog", async () => {
    const relation = { ...api.RELATION_DEFAULTS };
    listed(
      term("relation_verb", "fixes", {
        ...relation,
        origin: "seed",
        inverse: "fixed_by",
        created_by: "",
        updated_at: "1970-01-01T00:00:00Z",
        sha256: "absent",
      }),
      term("relation_verb", "replaces", { ...relation, origin: "namespace" }),
    );
    signIn("admin");
    render(<StructureTab />);
    const seed = await rowOf("fixes");
    expect(within(seed).getByText("Seed")).toBeInTheDocument();
    expect(within(seed).getByText("inverse fixed_by")).toBeInTheDocument();
    // A seed relation was never changed here: no 1970 date, no author.
    expect(within(seed).getByText("—")).toBeInTheDocument();
    expect(seed).not.toHaveTextContent("1970");
    const own = await rowOf("replaces");
    expect(within(own).queryByText("Seed")).toBeNull();
    expect(own).toHaveTextContent("by ana@acme.com");
    await userEvent.click(screen.getByRole("button", { name: "Edit fixes" }));
    const dialog = await screen.findByRole("dialog", { name: "Relation fixes" });
    expect(within(dialog).getByLabelText("Inverse")).toHaveValue("fixed_by");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // The focus is back on the row it opened from.
    expect(screen.getByRole("button", { name: "Edit fixes" })).toHaveFocus();
  });

  describe("seed terms", () => {
    /** The seed `caused_by` as the list serves it: stored or not, `sha` says. */
    const causedBy = (extra: Partial<OntologyEntry> = {}) =>
      term("relation_verb", "caused_by", {
        ...api.RELATION_DEFAULTS,
        origin: "seed",
        inverse: "causes",
        created_by: "",
        updated_at: "1970-01-01T00:00:00Z",
        sha256: "absent",
        memory_facts: false,
        ...extra,
      });
    /** What `setInherited` answers for a change from `previous` to `entry`. */
    const answered = (entry: OntologyEntry, previous: OntologyEntry, written = true): api.InheritedAnswer => ({
      entry,
      previous,
      written,
      consequence:
        "caused_by is used for memory facts in team; 8 stored facts written as causes read as caused_by, the other way.",
      folds: ["causes"],
    });
    const menuOf = async (name: string) => {
      await userEvent.click(within(await rowOf(name)).getByRole("button", { name: `Actions for ${name}` }));
      return screen.findByRole("menu");
    };
    /** A call held until the test answers it. */
    const held = <T,>() => {
      let answer: (value: T) => void = () => {};
      const promise = new Promise<T>((r) => (answer = r));
      return { promise, answer };
    };
    /** An org dry run's reach: `namespaces` reached, said in `lines`. */
    const reachOf = (namespaces: number, ...lines: string[]): api.Reach => ({
      namespaces,
      copied: { total: 0, names: [] },
      hidden: { total: 0, names: [] },
      lines,
    });

    it("says whether memory facts use a seed relation, and offers its changes in the menu, not Retire", async () => {
      listed(causedBy(), causedBy({ name: "blocks", inverse: "blocked_by", memory_facts: true, copy_of: "seed" }));
      signIn("admin");
      render(<StructureTab />);
      const unused = await rowOf("caused_by");
      expect(unused).toHaveTextContent("Used for links. Not used for memory facts.");
      expect(within(unused).queryByRole("button", { name: "Retire caused_by" })).toBeNull();
      const used = await rowOf("blocks");
      expect(used).toHaveTextContent("Used for memory facts");
      expect(used).toHaveTextContent("team's copy");
      let menu = await menuOf("caused_by");
      expect(
        within(menu)
          .getAllByRole("menuitem")
          .map((i) => i.textContent),
      ).toEqual(["Use for memory facts", "Hide in team"]);
      await userEvent.keyboard("{Escape}");
      menu = await menuOf("blocks");
      expect(
        within(menu)
          .getAllByRole("menuitem")
          .map((i) => i.textContent),
      ).toEqual(["Follow the seed", "Stop using for memory facts", "Hide in team"]);
    });

    // Fails if a tracker's Structure reads a memory-only panel, which its namespace cannot
    // answer, or leaves out its vocabulary.
    it("shows a tracker namespace its vocabulary alone, reading no memory panel", async () => {
      signIn("admin");
      render(<StructureTab tracker />);
      expect(await rowOf("works_at")).toBeInTheDocument();
      for (const read of [api.listRecordSchemas, api.listCategories]) expect(read).not.toHaveBeenCalled();
      expect(screen.queryByLabelText("JSON Schema")).toBeNull();
    });

    // Fails if a reload loses an org admin's scope, or another role's address keeps one it
    // has no switch for.
    it("opens the org's vocabulary from the address for an org admin alone", async () => {
      window.history.replaceState(null, "", "/settings?tab=structure&scope=org");
      signIn("admin");
      const whoami = useStore.getState().whoami as WhoAmI;
      useStore.setState({ whoami: { ...whoami, roles: ["org_admin"] } });
      render(<StructureTab />);
      await waitFor(() =>
        expect(api.listOntology).toHaveBeenCalledWith(
          expect.objectContaining({ namespace: "_org" }),
          expect.anything(),
        ),
      );
      expect(screen.getByRole("radio", { name: "Org acme" })).toBeChecked();
      cleanup();
      vi.mocked(api.listOntology).mockClear();
      signIn("admin");
      render(<StructureTab />);
      await rowOf("works_at");
      expect(new URLSearchParams(window.location.search).get("scope")).toBeNull();
      expect(api.listOntology).not.toHaveBeenCalledWith(
        expect.objectContaining({ namespace: "_org" }),
        expect.anything(),
      );
    });

    // Fails if a namespace is not told what its org changed, with what each change does
    // there, or how many more changes the notice leaves out.
    it("lists the org's latest changes with what each does here", async () => {
      vi.mocked(api.listOntology).mockResolvedValue({
        ...vocabulary(term("entity_type", "invoice", { origin: "org", sha256: "absent" })),
        orgChanges: [
          {
            kind: "entity_type",
            name: "invoice",
            change: "added",
            effect: "extraction offers it here",
            at: new Date().toISOString(),
            by: "ann",
          },
        ],
        orgChangesTotal: 4,
      });
      signIn("admin");
      render(<StructureTab />);
      const notice = await screen.findByRole("region", { name: "Changes by org acme" });
      expect(notice).toHaveTextContent("Org acme changed 4 terms in the last 7 days.");
      expect(notice).toHaveTextContent("Added invoice: extraction offers it here");
      expect(notice).toHaveTextContent("by ann");
      expect(notice).toHaveTextContent("3 more changes are not listed.");
    });

    // Fails if an org term's row offers Retire, or names the seed where it follows the org.
    it("offers an org term's copy Follow the org and Hide, never Retire", async () => {
      listed(
        term("entity_type", "invoice", {
          origin: "org",
          copy_of: "org",
          sha256: "e".repeat(64),
        }),
      );
      signIn("admin");
      render(<StructureTab />);
      const row = await rowOf("invoice");
      expect(row).toHaveTextContent("Org");
      expect(row).toHaveTextContent("team's copy: later org changes do not reach it");
      expect(within(row).queryByRole("button", { name: "Retire invoice" })).toBeNull();
      // The entity kind is the namespace's own, which a follow of the org term keeps.
      const menu = await menuOf("invoice");
      expect(
        within(menu)
          .getAllByRole("menuitem")
          .map((i) => i.textContent),
      ).toEqual(["Add entity kind", "Follow the org", "Hide in team"]);
    });

    /** Signs in an org admin, who has the scope switch. */
    const signInOrgAdmin = () => {
      signIn("admin");
      const whoami = useStore.getState().whoami as WhoAmI;
      useStore.setState({ whoami: { ...whoami, roles: ["org_admin"] } });
    };

    // Fails if Show them leaves a filter on that hides the changed terms, lists terms the
    // org did not change, or leaves the focus on a button that is gone.
    it("lists the terms the org changed on Show them, with the filters reset and the focus on the chip", async () => {
      window.history.replaceState(null, "", "/settings?tab=structure&filter=retired&origin=seed");
      const now = new Date().toISOString();
      vi.mocked(api.listOntology).mockResolvedValue({
        ...vocabulary(
          term("entity_type", "invoice", { origin: "org", sha256: "absent", inherited_updated_at: now }),
          term("relation_verb", "works_at", { origin: "namespace" }),
        ),
        orgChanges: [
          {
            kind: "entity_type",
            name: "invoice",
            change: "added",
            effect: "extraction offers it here",
            at: now,
            by: "ann",
          },
        ],
        orgChangesTotal: 2,
      });
      signIn("admin");
      render(<StructureTab />);
      const notice = await screen.findByRole("region", { name: "Changes by org acme" });
      expect(notice).toHaveTextContent("1 is listed; 1 were retired or hidden at org acme, or are hidden in team.");
      await userEvent.click(within(notice).getByRole("button", { name: "Show them" }));
      expect(await openButton("invoice")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit works_at" })).toBeNull();
      const remove = screen.getByRole("button", { name: "Remove filter: changed in the last 7 days" });
      expect(remove).toHaveFocus();
      expect([urlParam("changed"), urlParam("filter"), urlParam("origin")]).toEqual(["7d", null, null]);
      cleanup();
      // A reload keeps it; the chip's Remove lists every term again.
      render(<StructureTab />);
      expect(await openButton("invoice")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit works_at" })).toBeNull();
      await userEvent.click(screen.getByRole("button", { name: "Remove filter: changed in the last 7 days" }));
      expect(await openButton("works_at")).toBeInTheDocument();
      expect(urlParam("changed")).toBeNull();
    });

    // Fails if a notice offers Show them over a list it would empty.
    it("leaves Show them out when every change is retired or hidden", async () => {
      const now = new Date().toISOString();
      vi.mocked(api.listOntology).mockResolvedValue({
        ...vocabulary(
          term("entity_type", "invoice", {
            origin: "org",
            status: "tombstoned",
            off_at_org: "retired",
            inherited_updated_at: now,
          }),
        ),
        orgChanges: [{ kind: "entity_type", name: "invoice", change: "retired", effect: "x", at: now, by: "ann" }],
        orgChangesTotal: 1,
      });
      signIn("admin");
      render(<StructureTab />);
      const notice = await screen.findByRole("region", { name: "Changes by org acme" });
      expect(notice).toHaveTextContent("0 are listed; 1 were retired or hidden at org acme, or are hidden in team.");
      expect(within(notice).queryByRole("button", { name: "Show them" })).toBeNull();
    });

    // Fails if the org scope prints its reserved namespace, or keeps a namespace filter it
    // does not offer, which would empty its list.
    it("names the org at the org scope, never its reserved namespace, and lists its own terms under Set in org", async () => {
      window.history.replaceState(null, "", "/settings?tab=structure&scope=org&origin=namespace&filter=stale");
      listed(
        term("entity_type", "customer", { origin: "org" }),
        term("relation_verb", "caused_by", { origin: "seed", sha256: "absent" }),
      );
      signInOrgAdmin();
      render(<StructureTab />);
      expect(await openButton("customer")).toBeInTheDocument();
      expect(screen.getByLabelText("Origin")).toHaveTextContent("All");
      expect(screen.queryByRole("radio", { name: /Possibly stale/ })).toBeNull();
      await userEvent.click(screen.getByLabelText("Origin"));
      await userEvent.click(within(screen.getByRole("dialog")).getByText("Set in org acme"));
      await waitFor(() => expect(screen.queryByRole("button", { name: "Edit caused_by" })).toBeNull());
      expect(await openButton("customer")).toBeInTheDocument();
      expect(document.body.textContent).not.toContain("_org");
    });

    // Fails if a switch to the org scope carries a filter it does not offer.
    it("drops the filters the org scope does not offer on a switch to it", async () => {
      window.history.replaceState(null, "", "/settings?tab=structure&origin=namespace&filter=stale&changed=7d");
      signInOrgAdmin();
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("radio", { name: "Org acme" }));
      await waitFor(() => expect(urlParam("scope")).toBe("org"));
      expect([urlParam("origin"), urlParam("filter"), urlParam("changed")]).toEqual([null, null, null]);
    });

    // Fails if a switch of scope, which keeps the focus on the switch, leaves a screen reader
    // unaware the list below changed, or the org scope's help leaves the page's other
    // sections unnamed.
    it("announces the list a switch of scope shows, and names whose the other sections stay", async () => {
      signInOrgAdmin();
      render(<StructureTab />);
      await rowOf("works_at");
      // Opened from the address, not switched: nothing is announced.
      expect(screen.queryByText("team: 1 term")).toBeNull();
      const org = screen.getByRole("radio", { name: "Org acme" });
      await userEvent.click(org);
      const said = await screen.findByText("Org acme: 1 term");
      expect(said.closest('[role="status"]')).not.toBeNull();
      expect(org).toHaveFocus();
      expect(screen.getByRole("radiogroup", { name: "Vocabulary of" })).toHaveAccessibleDescription(
        "Every namespace of acme inherits these terms; each namespace can follow, copy or hide them. Other sections on this page are team's.",
      );
      await userEvent.click(screen.getByRole("radio", { name: "team" }));
      expect((await screen.findByText("team: 1 term")).closest('[role="status"]')).not.toBeNull();
      cleanup();
      // A tracker namespace's Structure tab shows the vocabulary alone.
      window.history.replaceState(null, "", "/settings?tab=structure&scope=org");
      render(<StructureTab tracker />);
      await rowOf("works_at");
      expect(screen.getByRole("radiogroup", { name: "Vocabulary of" })).toHaveAccessibleDescription(
        "Every namespace of acme inherits these terms; each namespace can follow, copy or hide them.",
      );
      expect(screen.queryByText("Org acme: 1 term")).toBeNull();
    });

    // Fails if the sentence a switch of scope said stays in the status line once the list
    // under it changed, where it would give a count the list no longer has.
    it("drops the switch's count once a filter changes the list", async () => {
      listed(
        term("entity_type", "customer"),
        term("entity_type", "invoice"),
        term("entity_type", "vendor", { status: "tombstoned" }),
      );
      signInOrgAdmin();
      render(<StructureTab />);
      await rowOf("customer");
      await userEvent.click(screen.getByRole("radio", { name: "Org acme" }));
      expect(await screen.findByText("Org acme: 2 terms")).toBeInTheDocument();
      await pick("Retired, rejected and hidden");
      expect(await openButton("vendor")).toBeInTheDocument();
      expect(screen.getByText("1 term")).toBeInTheDocument();
      expect(screen.queryByText(/Org acme: \d+ terms?/)).toBeNull();
    });

    it.each([
      [
        "the org scope",
        "scope=org",
        "Org acme has no terms of its own yet.",
        ["Add term", "Apply a file", "Add a starter vocabulary"],
      ],
      ["a tracker namespace", "", "team has no terms of its own yet.", ["Add term", "Apply a file"]],
    ])("offers %s its own ways to start", async (_scope, query, title, buttons) => {
      window.history.replaceState(null, "", `/settings?tab=structure&${query}`);
      listed(term("relation_verb", "caused_by", { origin: "seed", sha256: "absent" }));
      signInOrgAdmin();
      render(query ? <StructureTab /> : <StructureTab tracker />);
      const block = must((await screen.findByRole("heading", { name: title })).parentElement, "the first-run block");
      expect(
        within(block)
          .getAllByRole("button")
          .map((b) => b.textContent),
      ).toEqual(buttons);
    });

    // Fails if an org Use, or its Undo, is sent before its dry run's reach is confirmed, or
    // asked without the dry run's consequence above the reach, or if the Undo sends
    // `inherit_memory_facts`, which the org op refuses.
    it("uses a relation for memory facts at the org scope after its reach, and undoes it by Stop using", async () => {
      window.history.replaceState(null, "", "/settings?tab=structure&scope=org");
      const before = causedBy();
      const after = causedBy({ memory_facts: true, sha256: "e".repeat(64) });
      listed(before);
      const reach = reachOf(14, "Memory facts follow this in 12 namespaces; payments and ops keep their own setting.");
      const use = "caused_by is used for memory facts in org acme; facts written as causes read as caused_by.";
      const stop = "caused_by is no longer used for memory facts in org acme; facts keep their verb.";
      vi.mocked(api.setInherited)
        .mockResolvedValueOnce({ ...answered(after, before, false), consequence: use, reach })
        .mockResolvedValueOnce(answered(after, before))
        .mockResolvedValueOnce({ ...answered(before, after, false), consequence: stop, reach })
        .mockResolvedValueOnce(answered(before, after));
      signInOrgAdmin();
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Use for memory facts" }));
      const done = "caused_by is used for memory facts in org acme.";
      await waitFor(() => expect(toast).toHaveBeenCalledWith(done, "ok", expect.anything()));
      expect(vi.mocked(confirmAction).mock.calls[0][0]).toEqual({
        title: "Use caused_by for memory facts in 14 namespaces?",
        message: `${use}\n${reach.lines[0]}`,
        confirmLabel: "Use for memory facts",
      });
      toastAction(done).run();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("caused_by is no longer used for memory facts in org acme.", "ok"),
      );
      expect(vi.mocked(confirmAction).mock.calls[1][0]).toEqual({
        title: "Stop using caused_by for memory facts in 14 namespaces?",
        message: `${stop}\n${reach.lines[0]}`,
        confirmLabel: "Stop using for memory facts",
      });
      expect(vi.mocked(api.setInherited).mock.calls.map((c) => [c[1], c[2], c[3]?.dryRun ?? false])).toEqual([
        [before, "use_for_memory_facts", true],
        [before, "use_for_memory_facts", false],
        [after, "stop_using_for_memory_facts", true],
        [after, "stop_using_for_memory_facts", false],
      ]);
    });

    // Fails if a namespace's own memory-facts use cannot go back to the org's, or the row
    // does not say the org's changes stop at it.
    it("offers a namespace's own memory-facts use back to the org while the org layer is in play", async () => {
      const own = causedBy({ memory_facts: true, memory_facts_own: true, sha256: "e".repeat(64) });
      vi.mocked(api.listOntology).mockResolvedValue({ ...vocabulary(own), orgLayer: true });
      vi.mocked(api.setInherited).mockResolvedValueOnce(answered(causedBy(), own));
      signIn("admin");
      render(<StructureTab />);
      expect(await rowOf("caused_by")).toHaveTextContent("Set in team; org changes to it do not reach team.");
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Inherit memory-facts use from org acme" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(
          "team inherits caused_by's memory-facts use from org acme again.",
          "ok",
          expect.anything(),
        ),
      );
      expect(vi.mocked(api.setInherited).mock.lastCall?.[2]).toBe("inherit_memory_facts");
    });

    /** A copy of the org's invoice the org changed after it. */
    const changedCopy = () =>
      term("entity_type", "invoice", {
        origin: "org",
        copy_of: "org",
        description: "Billing's invoice",
        sha256: "e".repeat(64),
        updated_at: "2026-01-01T00:00:00Z",
        inherited_updated_at: "2026-02-01T00:00:00Z",
        inherited_updated_by: "ann",
        inherited_sha256: "b".repeat(64),
        inherited: { description: "The org's invoice", aliases: [] },
      });

    // Fails if the comparison lists fields that did not change, if Keep this copy leaves the
    // line up or forgets the version it kept, or if the focus is lost as the dialog closes.
    it("compares a copy with the org's changed term, and keeps the copy in this browser", async () => {
      listed(changedCopy());
      signIn("admin");
      render(<StructureTab />);
      const row = await rowOf("invoice");
      expect(row).toHaveTextContent("The org changed invoice after this copy (by ann)");
      await userEvent.click(within(row).getByRole("button", { name: "Review org change to invoice" }));
      const dialog = await screen.findByRole("dialog", { name: "Org acme changed invoice" });
      expect(
        within(dialog)
          .getAllByRole("row")
          .map((r) => r.textContent),
      ).toEqual(["FieldThis copyThe org's", "descriptionBilling's invoiceThe org's invoice"]);
      await userEvent.click(within(dialog).getByRole("button", { name: "Keep this copy" }));
      expect(toast).toHaveBeenCalledWith("Kept team's copy of invoice.", "ok");
      await waitFor(() => expect(screen.queryByText(/The org changed invoice/)).toBeNull());
      await waitFor(async () => expect(await openButton("invoice")).toHaveFocus());
      const kept = "loom_ontology_kept_v1:acme/team/entity_type/invoice";
      expect(localStorage.getItem(kept)).toBe("b".repeat(64));
      localStorage.removeItem(kept);
    });

    it("follows the org from the comparison", async () => {
      const copy = changedCopy();
      listed(copy);
      vi.mocked(api.setInherited).mockResolvedValueOnce(answered({ ...copy, copy_of: null }, copy));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(
        within(await rowOf("invoice")).getByRole("button", { name: "Review org change to invoice" }),
      );
      const dialog = await screen.findByRole("dialog", { name: "Org acme changed invoice" });
      await userEvent.click(within(dialog).getByRole("button", { name: "Follow the org" }));
      await waitFor(() => expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([copy, "follow"]));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("invoice follows the org again in team.", "ok", expect.anything()),
      );
    });

    // Fails if Use writes before the person read what it changes, if the confirm says a
    // spelling again apart from the consequence, which names its end, or if its Undo sends
    // the opposite choice where the namespace had made none.
    it("uses a seed relation for memory facts after a dry run's confirm, with an Undo back to the seed's default", async () => {
      const before = causedBy();
      const after = causedBy({ memory_facts: true, memory_facts_own: true, sha256: "e".repeat(64) });
      listed(before);
      vi.mocked(api.setInherited)
        .mockResolvedValueOnce(answered(after, before, false))
        .mockResolvedValueOnce(answered(after, before))
        .mockResolvedValueOnce(answered(before, after));
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Use for memory facts" }));
      await waitFor(() =>
        expect(confirmAction).toHaveBeenCalledWith({
          title: "Use caused_by for memory facts in team?",
          message:
            "caused_by is used for memory facts in team; 8 stored facts written as causes read as caused_by, the other way.",
          confirmLabel: "Use for memory facts",
        }),
      );
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("caused_by is used for memory facts in team.", "ok", expect.anything()),
      );
      expect(vi.mocked(api.setInherited).mock.calls.map((c) => [c[2], c[3]])).toEqual([
        ["use_for_memory_facts", { dryRun: true }],
        ["use_for_memory_facts", undefined],
      ]);
      toastAction("caused_by is used for memory facts in team.").run();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("caused_by takes the seed's memory-facts use in team again.", "ok"),
      );
      // Over the term as the change left it.
      expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([after, "inherit_memory_facts"]);
    });

    it("changes nothing when the person cancels Use", async () => {
      const before = causedBy();
      listed(before);
      vi.mocked(api.setInherited).mockResolvedValueOnce(answered(before, before, false));
      vi.mocked(confirmAction).mockResolvedValueOnce(false);
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Use for memory facts" }));
      await waitFor(() => expect(confirmAction).toHaveBeenCalled());
      expect(api.setInherited).toHaveBeenCalledTimes(1);
      expect(toast).not.toHaveBeenCalled();
    });

    // Fails if Use whose dry run meets an unfinished upgrade, which the change would meet
    // too, says the check failed rather than the change's own failure.
    it("says Use's own failure when its dry run meets an unfinished upgrade", async () => {
      listed(causedBy());
      const rollout = new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } });
      vi.mocked(api.setInherited).mockRejectedValueOnce(rollout);
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Use for memory facts" }));
      // Use itself stays in the row's menu: no Retry.
      await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't change caused_by", rollout, undefined));
      expect(toastErrorLine).not.toHaveBeenCalled();
      expect(confirmAction).not.toHaveBeenCalled();
      expect(api.setInherited).toHaveBeenCalledTimes(1);
    });

    it("hides a seed relation, lists it as hidden with Show again, and undoes the hide", async () => {
      const before = causedBy();
      const hidden = causedBy({ status: "tombstoned", hidden: true, sha256: "f".repeat(64) });
      listed(before);
      vi.mocked(api.setInherited)
        .mockResolvedValueOnce(answered(hidden, before))
        .mockResolvedValueOnce(answered(before, hidden));
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      listed(hidden);
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Hide in team" }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by is hidden in team.", "ok", expect.anything()));
      await pick("Retired, rejected and hidden");
      const row = await rowOf("caused_by");
      expect(within(row).getByText("Hidden")).toBeInTheDocument();
      // Off here, it is used for nothing.
      expect(row).not.toHaveTextContent("memory facts");
      expect(within(row).getByRole("button", { name: "Show again: caused_by" })).toBeInTheDocument();
      toastAction("caused_by is hidden in team.").run();
      await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by applies in team again.", "ok"));
      expect(vi.mocked(api.setInherited).mock.lastCall?.[2]).toBe("show");
    });

    // Fails if a pending copy's hide offers no Undo, or its Show says the unreviewed copy
    // applies: the server shows it back pending.
    it("hides a pending seed copy with an Undo that shows it back pending", async () => {
      const pending = causedBy({ status: "pending", copy_of: "seed", sha256: "e".repeat(64) });
      const hidden = causedBy({ status: "tombstoned", hidden: true, copy_of: "seed", sha256: "f".repeat(64) });
      listed(pending);
      vi.mocked(api.setInherited)
        .mockResolvedValueOnce(answered(hidden, pending))
        .mockResolvedValueOnce(answered(pending, hidden));
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Hide in team" }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by is hidden in team.", "ok", expect.anything()));
      toastAction("caused_by is hidden in team.").run();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("caused_by is pending in team again; accept it to use it.", "ok"),
      );
      expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([hidden, "show"]);
    });

    // Fails if a pending copy offers no way to drop it but Accept or a hide of the whole
    // relation, or if its follow offers an Undo: over the followed row a register refuses a
    // pending status.
    it("drops a pending seed copy with Follow the seed, with no Undo", async () => {
      const pending = causedBy({ status: "pending", copy_of: "seed", inverse: "causes", sha256: "e".repeat(64) });
      const followed = causedBy({ sha256: "f".repeat(64) });
      listed(pending);
      vi.mocked(api.setInherited).mockResolvedValueOnce(answered(followed, pending));
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      expect(
        within(menu)
          .getAllByRole("menuitem")
          .map((i) => i.textContent),
      ).toEqual(["Follow the seed", "Hide in team"]);
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Follow the seed" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("caused_by follows the seed again in team.", "ok", undefined),
      );
      expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([pending, "follow"]);
      expect(api.registerOntologyTerm).not.toHaveBeenCalled();
    });

    /** A namespace's Follow the seed of caused_by's copy, and its Undo, whose write fails with
     *  `err`. Answers the copy and the term as the follow left it. */
    const undoFollowFails = async (err: unknown) => {
      const before = causedBy({ copy_of: "seed", inverse: "led_to", sha256: "e".repeat(64) });
      const after = causedBy({ sha256: "f".repeat(64) });
      listed(before);
      vi.mocked(api.setInherited).mockResolvedValueOnce(answered(after, before));
      vi.mocked(api.registerOntologyTerm).mockRejectedValueOnce(err);
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Follow the seed" }));
      const said = "caused_by follows the seed again in team.";
      await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
      toastAction(said).run();
      await waitFor(() =>
        expect(vi.mocked(toastError).mock.lastCall?.slice(0, 2)).toEqual(["Couldn't change caused_by", err]),
      );
      return { before, after };
    };

    // Fails if a namespace's Undo of Follow the seed whose write failed short of a refusal
    // offers no Retry: no other control registers the dropped copy's fields again. The write
    // of a busy vocabulary (sent twice), a rate limit, an unfinished upgrade or a 401 saved
    // nothing, and a 401's session is signed in again with the page kept; one cut off or
    // answered with a server error may have saved, and its Retry goes over the same term,
    // which the server answers as unchanged or as moved.
    it.each([
      ["a sign-in in another tab", new ApiError({ status: 401, code: "SIGNED_IN_ELSEWHERE" })],
      [
        "an ended session",
        Object.assign(new ApiError({ status: 401, code: "UNAUTHENTICATED", message: "session ended" }), {
          sessionEnded: true,
        }),
      ],
      [
        "an unfinished upgrade",
        new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } }),
      ],
      [
        "a busy vocabulary",
        new ApiError({
          status: 503,
          code: "OVERLOADED",
          message: "another change to this vocabulary is being saved; retry shortly",
          detail: { retry_after_s: 1 },
        }),
      ],
      ["a rate limit", new ApiError({ status: 429, code: "RATE_LIMITED", detail: { retry_after_s: 1 } })],
      ["a lost connection", new TypeError("Failed to fetch")],
      ["a server error", new ApiError({ status: 500, code: "INTERNAL_ERROR", message: "boom" })],
    ])("offers Retry when an Undo of Follow the seed meets %s, and restores the copy", async (_, err) => {
      const { before, after } = await undoFollowFails(err);
      const retry = must(vi.mocked(toastError).mock.lastCall?.[2]?.action, "the Retry");
      expect(retry).toMatchObject({ label: "Retry", focus: true });
      vi.mocked(api.registerOntologyTerm).mockResolvedValueOnce({
        registered: true,
        written: true,
        sha256: "a".repeat(64),
        entry: before,
      });
      retry.run();
      await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by keeps its copy in team again.", "ok"));
      expect(vi.mocked(api.registerOntologyTerm).mock.calls.map((c) => [c[1].sha256, c[2]])).toEqual([
        [after.sha256, { ...api.RELATION_DEFAULTS, inverse: "led_to" }],
        [after.sha256, { ...api.RELATION_DEFAULTS, inverse: "led_to" }],
      ]);
    });

    // Fails if an Undo of Follow the seed that would meet the same answer again offers a
    // Retry: a refusal, or a copy stored without a field the server ignored.
    it.each([
      ["refused", new ApiError({ status: 422, code: "VALIDATION_ERROR", message: "no" })],
      ["not allowed", new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "no" })],
      ["stored without a field", new NotAppliedError("namespace.register_ontology", ["aliases"])],
    ])("offers no Retry when an Undo of Follow the seed is %s", async (_, err) => {
      await undoFollowFails(err);
      expect(vi.mocked(toastError).mock.lastCall?.[2]).toBeUndefined();
      expect(api.registerOntologyTerm).toHaveBeenCalledTimes(1);
    });

    it("says who changed a seed term after the list was read, and reads the list again", async () => {
      listed(causedBy());
      vi.mocked(api.setInherited).mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "CONFLICT",
          message: "moved",
          detail: {
            reason: "ontology_entry_moved",
            current_sha256: "a".repeat(64),
            changed_by: "bob@acme.com",
            changed_at: "",
          },
        }),
      );
      signIn("admin");
      render(<StructureTab />);
      const reads = vi.mocked(api.listOntology).mock.calls.length;
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Hide in team" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^bob@acme.com changed caused_by/), "info"),
      );
      await waitFor(() => expect(vi.mocked(api.listOntology).mock.calls.length).toBeGreaterThan(reads));
    });

    // Fails if an Undo refused as moved leaves the focus on the page's body: its opener, the
    // toast, left as it ran.
    it("gives the focus of an Undo refused as moved to the row's menu button", async () => {
      const before = causedBy({ memory_facts: true });
      const after = causedBy({ memory_facts: false, memory_facts_own: true, sha256: "e".repeat(64) });
      listed(before);
      vi.mocked(api.setInherited)
        .mockResolvedValueOnce(answered(after, before))
        .mockRejectedValueOnce(
          new ApiError({
            status: 409,
            code: "PRECONDITION_FAILED",
            message: "moved",
            detail: { reason: "ontology_entry_moved", changed_by: "bob@acme.com", changed_at: "" },
          }),
        );
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Stop using for memory facts" }));
      const done = "caused_by is no longer used for memory facts in team.";
      await waitFor(() => expect(toast).toHaveBeenCalledWith(done, "ok", expect.anything()));
      // The toast leaves as its Undo runs.
      (document.activeElement as HTMLElement | null)?.blur();
      toastAction(done).run();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^bob@acme.com changed caused_by/), "info"),
      );
      expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([after, "inherit_memory_facts"]);
      expect(screen.getByRole("button", { name: "Actions for caused_by" })).toHaveFocus();
      // Given back as a closing menu gives it: no tooltip covers the row's inline action.
      await new Promise((r) => setTimeout(r, 50));
      expect(screen.queryByRole("tooltip")).toBeNull();
    });

    // Fails if an Undo that went through leaves the focus on the page's body: its opener, the
    // toast, left as it ran.
    it("gives the focus of an Undo that went through to the row's menu button", async () => {
      const before = causedBy({ memory_facts: true });
      const after = causedBy({ memory_facts: false, memory_facts_own: true, sha256: "e".repeat(64) });
      listed(before);
      vi.mocked(api.setInherited)
        .mockResolvedValueOnce(answered(after, before))
        .mockResolvedValueOnce(answered(before, after));
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      listed(after);
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Stop using for memory facts" }));
      const done = "caused_by is no longer used for memory facts in team.";
      await waitFor(() => expect(toast).toHaveBeenCalledWith(done, "ok", expect.anything()));
      // The toast leaves as its Undo runs.
      (document.activeElement as HTMLElement | null)?.blur();
      listed(before);
      toastAction(done).run();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith("caused_by takes the seed's memory-facts use in team again.", "ok"),
      );
      await waitFor(() => expect(screen.getByRole("button", { name: "Actions for caused_by" })).toHaveFocus());
      expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([after, "inherit_memory_facts"]);
    });

    // Fails if an Undo pressed while another write of its row runs sends a second write of
    // the row, frees the row while that write still runs, or offers no Retry in place of the
    // Undo's toast, which left as it ran.
    it("undoes nothing while another write of the row runs, and keeps the row busy", async () => {
      const before = causedBy({ memory_facts: true });
      const after = causedBy({ memory_facts: false, memory_facts_own: true, sha256: "e".repeat(64) });
      listed(before);
      const hiding = held<api.InheritedAnswer>();
      vi.mocked(api.setInherited).mockResolvedValueOnce(answered(after, before)).mockReturnValueOnce(hiding.promise);
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(
        within(await menuOf("caused_by")).getByRole("menuitem", { name: "Stop using for memory facts" }),
      );
      const done = "caused_by is no longer used for memory facts in team.";
      await waitFor(() => expect(toast).toHaveBeenCalledWith(done, "ok", expect.anything()));
      await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Hide in team" }));
      await waitFor(() => expect(api.setInherited).toHaveBeenCalledTimes(2));
      pressUndo(done);
      expect(toast).toHaveBeenLastCalledWith(
        "Another change to caused_by is being saved; nothing was undone.",
        "info",
        expect.objectContaining({ action: expect.objectContaining({ label: "Retry", focus: true }) }),
      );
      expect(screen.getByRole("button", { name: "Actions for caused_by" })).toHaveFocus();
      await new Promise((r) => setTimeout(r, 50));
      expect(api.setInherited).toHaveBeenCalledTimes(2);
      /** Whether each item of the row's menu is unavailable, as while the row is busy. */
      const unavailable = async () => {
        const items = within(await menuOf("caused_by")).getAllByRole("menuitem");
        const off = items.map((item) => item.getAttribute("aria-disabled") === "true");
        await userEvent.keyboard("{Escape}");
        return off;
      };
      expect(await unavailable()).toEqual([true, true]);
      hiding.answer(answered(causedBy({ status: "tombstoned", hidden: true }), after));
      await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by is hidden in team.", "ok", expect.anything()));
      expect(await unavailable()).toEqual([false, false]);
    });

    it("says a server without the op does not support the change yet", async () => {
      listed(causedBy());
      vi.mocked(api.setInherited).mockRejectedValueOnce(
        new ApiError({ status: 404, code: "UNKNOWN_OP", message: "no" }),
      );
      signIn("admin");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Hide in team" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(
          "This server does not support hiding, showing or following inherited terms yet; try again after its upgrade.",
          "info",
          undefined,
        ),
      );
    });

    it("shows a viewer the seed changes unavailable", async () => {
      listed(causedBy());
      signIn("viewer");
      render(<StructureTab />);
      const menu = await menuOf("caused_by");
      for (const item of within(menu).getAllByRole("menuitem")) expect(item).toHaveAttribute("aria-disabled", "true");
    });

    it("shows a term's warnings on its row and the vocabulary's above the list", async () => {
      vi.mocked(api.listOntology).mockResolvedValue({
        entries: [
          term("relation_verb", "manages", {
            warnings: [{ code: "relation_lemma_collision", text: "manages and managed are stored as the same verb." }],
          }),
        ],
        delivery: null,
        warnings: [{ code: "types_over_offer", text: "Extraction offers up to 20 types per input." }],
      });
      signIn("admin");
      render(<StructureTab />);
      expect(await rowOf("manages")).toHaveTextContent("manages and managed are stored as the same verb.");
      expect(screen.getByText("Extraction offers up to 20 types per input.")).toBeInTheDocument();
    });

    describe("at the org scope", () => {
      beforeEach(() => window.history.replaceState(null, "", "/settings?tab=structure&scope=org"));
      const customer = (extra: Partial<OntologyEntry> = {}) =>
        term("entity_type", "customer", { origin: "org", sha256: "e".repeat(64), ...extra });
      const reach = reachOf(14, "Copied in payments.");
      /** What `confirmAction` was asked, in order. */
      const asked = () => vi.mocked(confirmAction).mock.calls.map((c) => c[0]);
      /** Whether each call of `send` was a dry run. */
      const dryRuns = (send: typeof api.registerOntologyTerm | typeof api.setInherited) =>
        vi.mocked(send).mock.calls.map((c) => c[3]?.dryRun ?? false);

      // Fails if an org term's status change, which every namespace that inherits it
      // follows, is written before its dry run's reach is confirmed, or after a Cancel.
      it.each([
        ["Retire customer", {}, "", "Retire customer for 14 namespaces?", "Retire", "Retired customer."],
        [
          "Accept customer",
          { status: "pending" as const },
          "",
          "Accept customer for 14 namespaces?",
          "Accept",
          "Accepted customer.",
        ],
        [
          "Reject",
          { status: "pending" as const },
          "",
          "Reject customer for 14 namespaces?",
          "Reject",
          "Rejected customer.",
        ],
        [
          "Restore customer",
          { status: "tombstoned" as const },
          "&filter=retired",
          "Restore customer for 14 namespaces?",
          "Restore",
          "Restored customer.",
        ],
      ])("%s asks with its reach first", async (control, extra, filter, title, confirmLabel, said) => {
        window.history.replaceState(null, "", `/settings?tab=structure&scope=org${filter}`);
        listed(customer(extra));
        vi.mocked(api.registerOntologyTerm).mockResolvedValue({
          registered: true,
          written: true,
          reach,
          sha256: "f".repeat(64),
          entry: customer({ rejected: control === "Reject" }),
        });
        signInOrgAdmin();
        render(<StructureTab />);
        const act = async () => {
          if (control === "Reject")
            await userEvent.click(within(await menuOf("customer")).getByRole("menuitem", { name: control }));
          else await userEvent.click(within(await rowOf("customer")).getByRole("button", { name: control }));
        };
        vi.mocked(confirmAction).mockResolvedValueOnce(false);
        await act();
        await waitFor(() => expect(asked()).toEqual([{ title, message: "Copied in payments.", confirmLabel }]));
        expect(dryRuns(api.registerOntologyTerm)).toEqual([true]);
        expect(toast).not.toHaveBeenCalled();
        await act();
        await waitFor(() =>
          expect(toast).toHaveBeenCalledWith(
            said,
            "ok",
            ...(said.startsWith("Re") && control !== "Restore customer" ? [expect.anything()] : []),
          ),
        );
        expect(dryRuns(api.registerOntologyTerm)).toEqual([true, true, false]);
      });

      // Fails if the Undo of an org retire restores the term for every namespace unasked, or
      // leaves the focus on the page as its toast leaves.
      it("asks with its reach before an Undo of a retire, the focus on its row", async () => {
        listed(customer());
        vi.mocked(api.registerOntologyTerm).mockResolvedValue({
          registered: true,
          written: true,
          reach,
          sha256: "f".repeat(64),
        });
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await rowOf("customer")).getByRole("button", { name: "Retire customer" }));
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Retired customer.", "ok", expect.anything()));
        pressUndo("Retired customer.");
        expect(await rowOf("customer")).toContainElement(document.activeElement as HTMLElement);
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored customer.", "ok"));
        expect(await rowOf("customer")).toContainElement(document.activeElement as HTMLElement);
        expect(asked().map((a) => a.title)).toEqual([
          "Retire customer for 14 namespaces?",
          "Restore customer for 14 namespaces?",
        ]);
        expect(vi.mocked(api.registerOntologyTerm).mock.calls.map((c) => [c[2], c[3]?.dryRun ?? false])).toEqual([
          [{ status: "tombstoned" }, true],
          [{ status: "tombstoned" }, false],
          [{ status: "accepted" }, true],
          [{ status: "accepted" }, false],
        ]);
      });

      // Fails if a seed relation's change at the org scope, which reaches every namespace
      // that inherits the org's state of it, is written before its dry run's reach is
      // confirmed, or if Stop using is asked without the dry run's consequence, which names
      // the spellings memory facts stop reading as the relation, above the reach.
      it.each([
        ["Hide in org acme", {}, "", "hide", "Hide caused_by for 14 namespaces?", "caused_by is hidden in org acme."],
        [
          "Show again: caused_by",
          { status: "tombstoned" as const, hidden: true, sha256: "e".repeat(64) },
          "&filter=retired",
          "show",
          "Show caused_by again for 14 namespaces?",
          "caused_by applies in org acme again.",
        ],
        [
          "Follow the seed",
          { copy_of: "seed" as const, sha256: "e".repeat(64) },
          "",
          "follow",
          "Follow the seed's caused_by for 14 namespaces?",
          "caused_by follows the seed again in org acme.",
        ],
        [
          "Stop using for memory facts",
          { memory_facts: true },
          "",
          "stop_using_for_memory_facts",
          "Stop using caused_by for memory facts in 14 namespaces?",
          "caused_by is no longer used for memory facts in org acme.",
        ],
      ])("%s asks with its reach first", async (control, extra, filter, action, title, said) => {
        window.history.replaceState(null, "", `/settings?tab=structure&scope=org${filter}`);
        const before = causedBy(extra);
        listed(before);
        // The org's Stop using, as the org op's dry run says it: the org layer holds no facts
        // to count.
        const orgStopSentence =
          "caused_by is no longer used for memory facts in org acme; facts keep their verb, so facts written as causes no longer read as caused_by.";
        const isStop = action === "stop_using_for_memory_facts";
        const dry = { ...answered(before, before, false), reach, ...(isStop ? { consequence: orgStopSentence } : {}) };
        vi.mocked(api.setInherited).mockResolvedValueOnce(dry).mockResolvedValueOnce(answered(before, before));
        signInOrgAdmin();
        render(<StructureTab />);
        if (control.startsWith("Show"))
          await userEvent.click(within(await rowOf("caused_by")).getByRole("button", { name: control }));
        else await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: control }));
        await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
        const confirmLabel = control.startsWith("Show") ? "Show again" : control;
        const message = isStop ? `${orgStopSentence}\nCopied in payments.` : "Copied in payments.";
        expect(asked()).toEqual([{ title, message, confirmLabel }]);
        expect(vi.mocked(api.setInherited).mock.calls.map((c) => [c[2], c[3]?.dryRun ?? false])).toEqual([
          [action, true],
          [action, false],
        ]);
      });

      // Fails if an org Undo, whose toast leaves as it runs, leaves the focus on the page and
      // the row free while its dry run runs, or writes before its reach is confirmed: the row
      // takes the focus, its menu button, where it has one, says "Checking reach…", as the
      // status line does, every action of the row is busy, and a Cancel writes nothing.
      it.each([
        [
          "Hide in org acme",
          {},
          { status: "tombstoned" as const, hidden: true },
          "",
          "caused_by is hidden in org acme.",
          "show",
          "Show caused_by again for 14 namespaces?",
          "Show again",
        ],
        [
          "Show again",
          { status: "tombstoned" as const, hidden: true },
          {},
          "&filter=retired",
          "caused_by applies in org acme again.",
          "hide",
          "Hide caused_by for 14 namespaces?",
          "Hide in org acme",
        ],
        [
          "Follow the seed",
          { copy_of: "seed" as const, inverse: "led_to" },
          {},
          "",
          "caused_by follows the seed again in org acme.",
          "copy",
          "Restore the copy of caused_by for 14 namespaces?",
          "Restore the copy",
        ],
      ])(
        "the Undo of %s asks with its reach, the row busy while it is checked",
        async (control, was, now, filter, said, back, title, confirmLabel) => {
          window.history.replaceState(null, "", `/settings?tab=structure&scope=org${filter}`);
          const before = causedBy({ ...was, sha256: "e".repeat(64) });
          const after = causedBy({ ...now, sha256: "f".repeat(64) });
          listed(before);
          vi.mocked(api.setInherited)
            .mockResolvedValueOnce({ ...answered(after, before, false), reach })
            .mockResolvedValueOnce(answered(after, before));
          const check = held<api.InheritedAnswer>();
          const copy = held<api.RegisterAnswer>();
          if (back === "copy") vi.mocked(api.registerOntologyTerm).mockReturnValueOnce(copy.promise);
          else vi.mocked(api.setInherited).mockReturnValueOnce(check.promise);
          signInOrgAdmin();
          render(<StructureTab />);
          if (control === "Show again")
            await userEvent.click(
              within(await rowOf("caused_by")).getByRole("button", { name: "Show again: caused_by" }),
            );
          else await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: control }));
          await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
          vi.mocked(confirmAction).mockResolvedValueOnce(false);
          pressUndo(said);
          const status = screen.getAllByRole("status").find((el) => el.closest(".max-w-4xl"));
          await waitFor(() => expect(status).toHaveTextContent("Checking reach…"));
          const row = await rowOf("caused_by");
          expect(row).toContainElement(document.activeElement as HTMLElement);
          const actions = within(row)
            .getAllByRole("button")
            .filter((b) => !b.hasAttribute("data-row-open"));
          expect(actions.length).toBeGreaterThan(0);
          for (const b of actions) expect(b).toHaveAttribute("aria-busy", "true");
          const menuButton = within(row).queryByRole("button", { name: "Checking reach…" });
          if (menuButton) {
            expect(menuButton).toHaveFocus();
            await userEvent.click(menuButton);
            for (const item of within(await screen.findByRole("menu")).getAllByRole("menuitem"))
              expect(item).toHaveAttribute("aria-disabled", "true");
            await userEvent.keyboard("{Escape}");
          }
          if (back === "copy") copy.answer({ registered: true, written: false, reach, sha256: after.sha256 });
          else check.answer({ ...answered(before, after, false), reach });
          await waitFor(() => expect(asked()).toHaveLength(2));
          expect(asked()[1]).toEqual({ title, message: "Copied in payments.", confirmLabel });
          await waitFor(() => expect(status).not.toHaveTextContent("Checking reach…"));
          for (const b of actions) expect(b).not.toHaveAttribute("aria-busy");
          // The Undo's dry run, over the term as the change left it, and no write after the Cancel.
          const sent = (send: typeof api.registerOntologyTerm | typeof api.setInherited) =>
            vi.mocked(send).mock.calls.map((c) => [c[1].sha256, c[2], c[3]?.dryRun ?? false]);
          if (back === "copy") {
            expect(sent(api.registerOntologyTerm)).toEqual([
              [after.sha256, expect.objectContaining({ inverse: "led_to" }), true],
            ]);
            expect(dryRuns(api.setInherited)).toEqual([true, false]);
          } else {
            expect(api.registerOntologyTerm).not.toHaveBeenCalled();
            expect(sent(api.setInherited).slice(2)).toEqual([[after.sha256, back, true]]);
          }
        },
      );

      // Fails if an org retire's Undo, whose row the Show filter no longer draws, says
      // nothing while its reach is checked.
      it("says Checking reach… in the status line while the row of an Undo is not drawn", async () => {
        listed(customer());
        const check = held<api.RegisterAnswer>();
        vi.mocked(api.registerOntologyTerm)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: "e".repeat(64) })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "f".repeat(64) })
          .mockReturnValueOnce(check.promise);
        signInOrgAdmin();
        render(<StructureTab />);
        const retire = within(await rowOf("customer")).getByRole("button", { name: "Retire customer" });
        // Read again after the retire, the term is retired: Accepted and pending leaves it out.
        listed(customer({ status: "tombstoned" }));
        await userEvent.click(retire);
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Retired customer.", "ok", expect.anything()));
        await waitFor(() => expect(screen.queryByRole("button", { name: "Edit customer" })).toBeNull());
        vi.mocked(confirmAction).mockResolvedValueOnce(false);
        toastAction("Retired customer.").run();
        const status = screen.getAllByRole("status").find((el) => el.closest(".max-w-4xl"));
        await waitFor(() => expect(status).toHaveTextContent("Checking reach…"));
        check.answer({ registered: true, written: false, reach, sha256: "f".repeat(64) });
        await waitFor(() => expect(asked().at(-1)?.title).toBe("Restore customer for 14 namespaces?"));
        expect(status).not.toHaveTextContent("Checking reach…");
        expect(dryRuns(api.registerOntologyTerm)).toEqual([true, false, true]);
      });

      // Fails if the drop of a shadowed decision relation's copy at the org scope asks twice,
      // asks without what the drop keeps or without its reach, offers it as other than the
      // danger the namespace's confirm offers, follows before its reach is confirmed, or names
      // a namespace's copy, not the org's, in its row, its menu item or its toast.
      it("drops a decision relation's copy at the org scope after one danger confirm with its reach", async () => {
        const supersedes = causedBy({
          name: "supersedes",
          inverse: "superseded_by",
          reserved: true,
          shadowed: true,
          copy_of: "seed",
          sha256: "d".repeat(64),
        });
        listed(supersedes);
        const dry = { ...answered(supersedes, supersedes, false), reach };
        vi.mocked(api.setInherited)
          .mockResolvedValueOnce(dry)
          .mockResolvedValueOnce(dry)
          .mockResolvedValueOnce(answered(supersedes, supersedes));
        vi.mocked(confirmAction).mockResolvedValueOnce(false);
        signInOrgAdmin();
        render(<StructureTab />);
        expect(
          await screen.findByText(
            "Org acme keeps its own copy of the supersedes relation's fields, which links no longer use. Register it under another name, point source profiles and schemas at that name, then drop the copy from the row's menu.",
          ),
        ).toBeInTheDocument();
        const drop = async () => {
          await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
          await userEvent.click(await screen.findByRole("menuitem", { name: "Drop org acme's copy" }));
        };
        await drop();
        await waitFor(() =>
          expect(asked()).toEqual([
            {
              title: "Follow the seed's supersedes for 14 namespaces?",
              message:
                "Links already ignore it. The copy's description and memory-facts use stay in org acme.\n" +
                "Copied in payments.",
              confirmLabel: "Follow the seed",
              danger: true,
            },
          ]),
        );
        expect(dryRuns(api.setInherited)).toEqual([true]);
        await drop();
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Dropped org acme's copy of supersedes", "ok"));
        expect(asked()).toHaveLength(2);
        expect(vi.mocked(api.setInherited).mock.calls.map((c) => [c[2], c[3]?.dryRun ?? false])).toEqual([
          ["follow", true],
          ["follow", true],
          ["follow", false],
        ]);
      });

      // Fails if a dry run's refusal opens a confirm, or is not said as the change's own.
      it("opens no confirm when the dry run is refused, and says who changed the term", async () => {
        listed(causedBy());
        vi.mocked(api.setInherited).mockRejectedValueOnce(
          new ApiError({
            status: 409,
            code: "PRECONDITION_FAILED",
            message: "caused_by changed since it was read",
            detail: { reason: "ontology_entry_moved", changed_by: "ann@acme.com", changed_at: "" },
          }),
        );
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Hide in org acme" }));
        await waitFor(() =>
          expect(toast).toHaveBeenCalledWith(expect.stringContaining("ann@acme.com changed caused_by"), "info"),
        );
        expect(confirmAction).not.toHaveBeenCalled();
        expect(dryRuns(api.setInherited)).toEqual([true]);
      });

      /** A request that ended as a fetch does when the connection drops. */
      const lost = new TypeError("Failed to fetch");
      /** The org's two pending terms from engineering@1, as listed, exported, planned with
       *  `reach` and applied. */
      const pendingStarter = () => {
        const pending = (name: string) => customer({ name, status: "pending", source: "starter:engineering@1" });
        listed(pending("team"), pending("incident"));
        vi.mocked(api.exportOntology).mockResolvedValue({
          document: JSON.stringify({
            format: "loom-ontology/1",
            terms: ["team", "incident"].map((name) => ({ kind: "entity_type", name, status: "pending" })),
          }),
          format: "json",
          terms: 2,
          partial: { code_refs_hidden: 0, unreadable: [] },
        });
        const planned = { rows: [], totals: {}, plan_sha256: "x", expect: [], reach };
        vi.mocked(api.planOntology).mockResolvedValue(planned);
        vi.mocked(api.applyOntology).mockResolvedValue({ ...planned, applied: { written: 2, skipped: [] } });
        return planned;
      };

      // Fails if a row action whose dry run failed short of a refusal says the change may
      // have been saved, though only the dry run was sent, or asks or writes after it, or
      // offers a Retry beside the row's own control.
      it.each([
        ["Retire customer", customer, api.registerOntologyTerm],
        ["Hide in org acme", causedBy, api.setInherited],
        ["Use for memory facts", causedBy, api.setInherited],
      ])("says nothing was saved when the dry run of %s cannot be read", async (control, row, send) => {
        const e = row();
        listed(e);
        vi.mocked(send).mockRejectedValueOnce(lost);
        signInOrgAdmin();
        render(<StructureTab />);
        if (control.startsWith("Retire"))
          await userEvent.click(within(await rowOf(e.name)).getByRole("button", { name: control }));
        else await userEvent.click(within(await menuOf(e.name)).getByRole("menuitem", { name: control }));
        await waitFor(() =>
          expect(toastErrorLine).toHaveBeenCalledWith(
            `Could not check where ${e.name} reaches. Nothing was saved. Lost connection to Loom.`,
            lost,
            undefined,
          ),
        );
        expect(toastError).not.toHaveBeenCalled();
        expect(confirmAction).not.toHaveBeenCalled();
        expect(dryRuns(send)).toEqual([true]);
      });

      /** The Retry the toast `text` offers, which says a failed Undo saved nothing. */
      const retryOf = async (text: string) => {
        await waitFor(() => expect(toastErrorLine).toHaveBeenCalledWith(text, lost, expect.anything()));
        const call = vi.mocked(toastErrorLine).mock.calls.find((c) => c[0] === text);
        return must(call?.[2]?.action, `the action of the toast "${text}"`);
      };

      // Fails if an org Undo of Follow the seed whose dry run failed short of a refusal offers
      // no Retry: its toast left as the Undo ran, and no row control registers the dropped
      // copy's fields again. The Retry sends that Undo again, the same fields over the term as
      // the follow left it, asked with its reach.
      it("offers Retry when the dry run of an Undo of Follow the seed cannot be read, and restores the copy", async () => {
        const before = causedBy({ copy_of: "seed", inverse: "led_to", sha256: "e".repeat(64) });
        const after = causedBy({ sha256: "f".repeat(64) });
        listed(before);
        vi.mocked(api.setInherited)
          .mockResolvedValueOnce({ ...answered(after, before, false), reach })
          .mockResolvedValueOnce(answered(after, before));
        vi.mocked(api.registerOntologyTerm)
          .mockRejectedValueOnce(lost)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: after.sha256 })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "a".repeat(64), entry: before });
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Follow the seed" }));
        const said = "caused_by follows the seed again in org acme.";
        await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
        pressUndo(said);
        const retry = await retryOf(
          "Could not check where caused_by reaches. Nothing was saved. Lost connection to Loom.",
        );
        // Retry takes the focus from the row, where the Undo left it, as the toast shows.
        expect(retry).toMatchObject({ label: "Retry", focus: true });
        expect(await rowOf("caused_by")).toContainElement(document.activeElement as HTMLElement);
        expect(asked()).toHaveLength(1);
        pressInToast(retry);
        expect(await rowOf("caused_by")).toContainElement(document.activeElement as HTMLElement);
        await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by keeps its copy in org acme again.", "ok"));
        expect(asked().map((a) => a.title)).toEqual([
          "Follow the seed's caused_by for 14 namespaces?",
          "Restore the copy of caused_by for 14 namespaces?",
        ]);
        const copy = { ...api.RELATION_DEFAULTS, inverse: "led_to" };
        expect(
          vi.mocked(api.registerOntologyTerm).mock.calls.map((c) => [c[1].sha256, c[2], c[3]?.dryRun ?? false]),
        ).toEqual([
          [after.sha256, copy, true],
          [after.sha256, copy, true],
          [after.sha256, copy, false],
        ]);
        expect(dryRuns(api.setInherited)).toEqual([true, false]);
      });

      // Fails if an org Undo of a retire whose dry run failed short of a refusal offers no
      // Retry, or if the Retry restores other than the Undo would have.
      it("offers Retry when the dry run of an Undo of a retire cannot be read, and restores the term", async () => {
        listed(customer());
        vi.mocked(api.registerOntologyTerm)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: "e".repeat(64) })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "f".repeat(64) })
          .mockRejectedValueOnce(lost)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: "f".repeat(64) })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "a".repeat(64) });
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await rowOf("customer")).getByRole("button", { name: "Retire customer" }));
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Retired customer.", "ok", expect.anything()));
        pressUndo("Retired customer.");
        pressInToast(
          await retryOf("Could not check where customer reaches. Nothing was saved. Lost connection to Loom."),
        );
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored customer.", "ok"));
        expect(asked().at(-1)?.title).toBe("Restore customer for 14 namespaces?");
        expect(
          vi.mocked(api.registerOntologyTerm).mock.calls.map((c) => [c[1].sha256, c[2], c[3]?.dryRun ?? false]),
        ).toEqual([
          ["e".repeat(64), { status: "tombstoned" }, true],
          ["e".repeat(64), { status: "tombstoned" }, false],
          ["f".repeat(64), { status: "accepted" }, true],
          ["f".repeat(64), { status: "accepted" }, true],
          ["f".repeat(64), { status: "accepted" }, false],
        ]);
      });

      /** The `onLeave` of the toast of an org Undo of a retire whose dry run lost its
       *  connection: what runs once that toast's card is off the page, its Retry not pressed. */
      const retryLeaves = async () => {
        listed(customer());
        vi.mocked(api.registerOntologyTerm)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: "e".repeat(64) })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "f".repeat(64) })
          .mockRejectedValueOnce(lost);
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await rowOf("customer")).getByRole("button", { name: "Retire customer" }));
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Retired customer.", "ok", expect.anything()));
        pressUndo("Retired customer.");
        const text = "Could not check where customer reaches. Nothing was saved. Lost connection to Loom.";
        await waitFor(() => expect(toastErrorLine).toHaveBeenCalledWith(text, lost, expect.anything()));
        const opts = vi.mocked(toastErrorLine).mock.calls.find((c) => c[0] === text)?.[2];
        return must(opts?.onLeave, "the onLeave of the Retry's toast");
      };

      // Fails if the toast of a failed Undo's Retry, gone without the Retry, leaves the focus
      // it held on the page's body rather than giving it back to the Undo's row.
      it("gives the row the focus the toast of an Undo's Retry dropped as it left", async () => {
        const onLeave = await retryLeaves();
        // The toast's card, gone, held the focus: it is on the page's body.
        (document.activeElement as HTMLElement | null)?.blur();
        onLeave();
        expect(await rowOf("customer")).toContainElement(document.activeElement as HTMLElement);
      });

      // Fails if the toast of a failed Undo's Retry takes, as it leaves, a focus the person put
      // on another toast: pushed off the stack, or dismissed by a click that focuses nothing,
      // it held no focus.
      it("leaves a focus on another toast where it is when the toast of an Undo's Retry leaves", async () => {
        const onLeave = await retryLeaves();
        const viewport = document.body.appendChild(document.createElement("div"));
        viewport.setAttribute("data-toast-viewport", "");
        const other = viewport.appendChild(document.createElement("button"));
        other.focus();
        onLeave();
        expect(other).toHaveFocus();
        viewport.remove();
      });

      // Fails if an org Undo whose dry run was refused, such as for a role the person signed in
      // now lacks, offers a Retry that would meet the same refusal, as the namespace's Undo
      // refused so offers none. Only the dry run was sent, and its toast says so.
      it.each([
        ["not allowed", new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "no" })],
        ["a bad request", new ApiError({ status: 400, code: "BAD_REQUEST", message: "no" })],
      ])("offers no Retry when the dry run of an Undo of Follow the seed is %s", async (_, refused) => {
        const before = causedBy({ copy_of: "seed", inverse: "led_to", sha256: "e".repeat(64) });
        const after = causedBy({ sha256: "f".repeat(64) });
        listed(before);
        vi.mocked(api.setInherited)
          .mockResolvedValueOnce({ ...answered(after, before, false), reach })
          .mockResolvedValueOnce(answered(after, before));
        vi.mocked(api.registerOntologyTerm).mockRejectedValueOnce(refused);
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Follow the seed" }));
        const said = "caused_by follows the seed again in org acme.";
        await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
        pressUndo(said);
        await waitFor(() =>
          expect(toastErrorLine).toHaveBeenCalledWith(
            expect.stringMatching(/^Could not check where caused_by reaches\. Nothing was saved\. /),
            refused,
            undefined,
          ),
        );
        expect(dryRuns(api.registerOntologyTerm)).toEqual([true]);
      });

      // Fails if an org Undo of Follow the seed whose confirmed write meets a 401 offers no
      // Retry: the session is signed in again with the page kept, and no other control
      // registers the dropped copy's fields again. The Retry asks with the reach again and
      // sends the same fields over the term as the follow left it.
      it("offers Retry when the write of an org Undo of Follow the seed meets a 401, and restores the copy", async () => {
        const before = causedBy({ copy_of: "seed", inverse: "led_to", sha256: "e".repeat(64) });
        const after = causedBy({ sha256: "f".repeat(64) });
        listed(before);
        vi.mocked(api.setInherited)
          .mockResolvedValueOnce({ ...answered(after, before, false), reach })
          .mockResolvedValueOnce(answered(after, before));
        const signedOut = new ApiError({ status: 401, code: "SIGNED_IN_ELSEWHERE" });
        vi.mocked(api.registerOntologyTerm)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: after.sha256 })
          .mockRejectedValueOnce(signedOut)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: after.sha256 })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "a".repeat(64), entry: before });
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Follow the seed" }));
        const said = "caused_by follows the seed again in org acme.";
        await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
        pressUndo(said);
        await waitFor(() =>
          expect(vi.mocked(toastError).mock.lastCall?.slice(0, 2)).toEqual(["Couldn't change caused_by", signedOut]),
        );
        const retry = must(vi.mocked(toastError).mock.lastCall?.[2]?.action, "the Retry");
        expect(retry).toMatchObject({ label: "Retry", focus: true });
        pressInToast(retry);
        await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by keeps its copy in org acme again.", "ok"));
        const copy = { ...api.RELATION_DEFAULTS, inverse: "led_to" };
        expect(
          vi.mocked(api.registerOntologyTerm).mock.calls.map((c) => [c[1].sha256, c[2], c[3]?.dryRun ?? false]),
        ).toEqual([
          [after.sha256, copy, true],
          [after.sha256, copy, false],
          [after.sha256, copy, true],
          [after.sha256, copy, false],
        ]);
      });

      // Fails if a failed Undo takes the focus, to its Retry or its row, from a control the
      // person moved to while the Undo's dry run ran: Find, another control of the row, or a
      // button of another toast, which the Undo's own toast, gone by then, is not.
      it.each([
        ["Find", async () => screen.getByLabelText("Find a term")],
        [
          "another control of the row",
          async () => within(await rowOf("customer")).getByRole("button", { name: "Retire customer" }),
        ],
        [
          "another toast",
          async () => {
            const viewport = document.body.appendChild(document.createElement("div"));
            viewport.setAttribute("data-toast-viewport", "");
            return viewport.appendChild(document.createElement("button"));
          },
        ],
      ])("leaves the focus on %s, where the person moved it while the dry run of an Undo ran", async (_, moveTo) => {
        listed(customer());
        let fail: (err: unknown) => void = () => {};
        vi.mocked(api.registerOntologyTerm)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: "e".repeat(64) })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "f".repeat(64) })
          .mockImplementationOnce(() => new Promise<never>((_, reject) => (fail = reject)));
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await rowOf("customer")).getByRole("button", { name: "Retire customer" }));
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Retired customer.", "ok", expect.anything()));
        pressUndo("Retired customer.");
        expect(await rowOf("customer")).toContainElement(document.activeElement as HTMLElement);
        const moved = await moveTo();
        moved.focus();
        fail(lost);
        const retry = await retryOf(
          "Could not check where customer reaches. Nothing was saved. Lost connection to Loom.",
        );
        expect(retry.focus).toBe(false);
        expect(moved).toHaveFocus();
        moved.closest("[data-toast-viewport]")?.remove();
      });

      const unsupported =
        "This server does not support hiding, showing or following inherited terms yet; try again after its upgrade.";
      // Fails if an Undo of Follow the seed refused until every server runs the release, or
      // by a server without the op, offers no Retry: nothing was saved, and no other control
      // registers the dropped copy's fields again.
      it.each([
        [
          "until every server runs the release",
          new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } }),
          () => vi.mocked(toastError).mock.calls.find((c) => c[0] === "Couldn't change caused_by")?.[2]?.action,
        ],
        [
          "by a server without the op",
          new ApiError({ status: 404, code: "UNKNOWN_OP", message: "no" }),
          () => vi.mocked(toast).mock.calls.find((c) => c[0] === unsupported)?.[2]?.action,
        ],
      ])(
        "offers Retry when an Undo of Follow the seed is refused %s, and restores the copy",
        async (_, refused, offered) => {
          const before = causedBy({ copy_of: "seed", inverse: "led_to", sha256: "e".repeat(64) });
          const after = causedBy({ sha256: "f".repeat(64) });
          listed(before);
          vi.mocked(api.setInherited)
            .mockResolvedValueOnce({ ...answered(after, before, false), reach })
            .mockResolvedValueOnce(answered(after, before));
          vi.mocked(api.registerOntologyTerm)
            .mockRejectedValueOnce(refused)
            .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: after.sha256 })
            .mockResolvedValueOnce({ registered: true, written: true, sha256: "a".repeat(64), entry: before });
          signInOrgAdmin();
          render(<StructureTab />);
          await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Follow the seed" }));
          const said = "caused_by follows the seed again in org acme.";
          await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
          pressUndo(said);
          await waitFor(() => expect(offered()).toMatchObject({ label: "Retry", focus: true }));
          pressInToast(must(offered(), "the Retry"));
          await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by keeps its copy in org acme again.", "ok"));
          expect(dryRuns(api.registerOntologyTerm)).toEqual([true, true, false]);
        },
      );

      // Fails if a Retry pressed while another change of the row is being saved, such as a
      // Hide whose confirm is open, offers nothing to press once that change ends: the
      // Retry's toast left as it ran, and the copy's fields would be lost.
      it("offers Retry again when a Retry meets another change of the row, and restores the copy after it", async () => {
        const before = causedBy({ copy_of: "seed", inverse: "led_to", sha256: "e".repeat(64) });
        const after = causedBy({ sha256: "f".repeat(64) });
        listed(before);
        vi.mocked(api.setInherited)
          .mockResolvedValueOnce({ ...answered(after, before, false), reach })
          .mockResolvedValueOnce(answered(after, before))
          .mockResolvedValueOnce({
            ...answered(causedBy({ status: "tombstoned", hidden: true }), after, false),
            reach,
          });
        vi.mocked(api.registerOntologyTerm)
          .mockRejectedValueOnce(lost)
          .mockResolvedValueOnce({ registered: true, written: false, reach, sha256: after.sha256 })
          .mockResolvedValueOnce({ registered: true, written: true, sha256: "a".repeat(64), entry: before });
        const hiding = held<boolean>();
        vi.mocked(confirmAction).mockResolvedValueOnce(true).mockReturnValueOnce(hiding.promise);
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Follow the seed" }));
        const said = "caused_by follows the seed again in org acme.";
        await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok", expect.anything()));
        pressUndo(said);
        const retry = await retryOf(
          "Could not check where caused_by reaches. Nothing was saved. Lost connection to Loom.",
        );
        await userEvent.click(within(await menuOf("caused_by")).getByRole("menuitem", { name: "Hide in org acme" }));
        await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(2));
        pressInToast(retry);
        const busy = "Another change to caused_by is being saved; nothing was undone.";
        expect(toast).toHaveBeenLastCalledWith(busy, "info", expect.anything());
        expect(api.registerOntologyTerm).toHaveBeenCalledTimes(1);
        // The Hide is cancelled, which frees the row.
        hiding.answer(false);
        await new Promise((r) => setTimeout(r, 0));
        pressInToast(toastAction(busy));
        await waitFor(() => expect(toast).toHaveBeenCalledWith("caused_by keeps its copy in org acme again.", "ok"));
        expect(asked().at(-1)?.title).toBe("Restore the copy of caused_by for 14 namespaces?");
        expect(
          vi.mocked(api.registerOntologyTerm).mock.calls.map((c) => [c[1].sha256, c[2], c[3]?.dryRun ?? false]),
        ).toEqual([
          [after.sha256, { ...api.RELATION_DEFAULTS, inverse: "led_to" }, true],
          [after.sha256, { ...api.RELATION_DEFAULTS, inverse: "led_to" }, true],
          [after.sha256, { ...api.RELATION_DEFAULTS, inverse: "led_to" }, false],
        ]);
        expect(dryRuns(api.setInherited)).toEqual([true, false, true]);
      });

      // Fails if Accept all on the org's pending starter terms drops the focus while the
      // export and plan of its reach run (Click UI's `loading` disables the button), or says
      // nothing meanwhile.
      it("keeps the focus on Accept all and says Checking reach… while its reach is read", async () => {
        const planned = pendingStarter();
        const plan = held<api.OntologyPlan>();
        vi.mocked(api.planOntology).mockReturnValueOnce(plan.promise);
        signInOrgAdmin();
        render(<StructureTab />);
        const accept = await screen.findByRole("button", { name: "Accept all 2 terms from engineering@1" });
        await userEvent.click(accept);
        // In the page's status line: no dialog is open to hide it from a screen reader.
        await waitFor(() => expect(screen.getByText("Checking reach…").closest("p")).toHaveAttribute("role", "status"));
        expect(accept).toHaveAttribute("aria-busy", "true");
        expect(accept).toHaveFocus();
        plan.answer(planned);
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Accepted 2 terms from engineering@1.", "ok"));
        expect(screen.queryByText("Checking reach…")).toBeNull();
        expect(asked()).toEqual([
          {
            title: "Accept 2 terms from engineering@1 for 14 namespaces?",
            message: "Copied in payments.",
            confirmLabel: "Accept all 2 terms from engineering@1",
          },
        ]);
      });

      /** The org's `service` over its live subtypes, exported and planned with `reach`. */
      const typeTree = (status: OntologyEntry["status"] = "accepted") => {
        const service = customer({ name: "service", status });
        const micro = customer({ name: "microservice", status, parent_type: "service" });
        listed(service, micro);
        vi.mocked(api.exportOntology).mockResolvedValue({
          document: JSON.stringify({
            format: "loom-ontology/1",
            terms: [
              { kind: "entity_type", name: "service", status },
              { kind: "entity_type", name: "microservice", status, parent_type: "service" },
            ],
          }),
          format: "json",
          terms: 2,
          partial: { code_refs_hidden: 0, unreadable: [] },
        });
        const planned = { rows: [], totals: {}, plan_sha256: "x", expect: [], reach };
        vi.mocked(api.planOntology).mockResolvedValue(planned);
        vi.mocked(api.applyOntology).mockResolvedValue({ ...planned, applied: { written: 2, skipped: [] } });
      };

      // Fails if the parent-type dialog's action applies for every namespace before the
      // plan's reach is confirmed, says nothing while that reach is checked, disables the
      // button pressed meanwhile (which drops the focus from it in a browser), or a Cancel
      // there closes the dialog it was asked from.
      it("retires a parent type and its subtypes once the plan's reach is confirmed", async () => {
        typeTree();
        const plan = held<api.OntologyPlan>();
        vi.mocked(api.planOntology).mockReturnValueOnce(plan.promise);
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(within(await rowOf("service")).getByRole("button", { name: "Retire service" }));
        const dialog = await screen.findByRole("dialog", { name: "Retire service?" });
        vi.mocked(confirmAction).mockResolvedValueOnce(false);
        const detach = within(dialog).getByRole("button", { name: "Make it top-level, then retire" });
        await userEvent.click(detach);
        await waitFor(() => expect(within(dialog).getByRole("status")).toHaveTextContent("Checking reach…"));
        expect(detach).toHaveAttribute("aria-busy", "true");
        expect(detach).toBeEnabled();
        expect(detach).toHaveFocus();
        plan.answer({ rows: [], totals: {}, plan_sha256: "x", expect: [], reach });
        await waitFor(() =>
          expect(asked()).toEqual([
            {
              title: "Make microservice top-level, then retire service, for 14 namespaces?",
              message: "Copied in payments.",
              confirmLabel: "Make it top-level, then retire",
            },
          ]),
        );
        expect(api.applyOntology).not.toHaveBeenCalled();
        expect(screen.getByRole("dialog", { name: "Retire service?" })).toBeInTheDocument();
        expect(within(dialog).getByRole("status")).toBeEmptyDOMElement();
        await waitFor(() => expect(detach).not.toHaveAttribute("aria-busy"));
        expect(detach).toHaveFocus();
        await userEvent.click(within(dialog).getByRole("button", { name: "Retire service and its subtype" }));
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Retired service and its subtype.", "ok"));
        expect(asked().at(-1)?.title).toBe("Retire service and its subtype for 14 namespaces?");
        expect(api.applyOntology).toHaveBeenCalledTimes(1);
      });

      // Fails if closing the parent-type dialog while its reach is checked leaves the action
      // running: the reach confirm then opens after the dialog closed, and a yes applies.
      it.each(["Cancel", "Escape"])(
        "ends the parent-type dialog's action on %s while its reach is checked",
        async (how) => {
          typeTree();
          // The plan ends as a fetch does when its signal aborts.
          vi.mocked(api.planOntology).mockImplementationOnce(
            (_id, _request, opts) =>
              new Promise((_answer, fail) => opts?.signal?.addEventListener("abort", () => fail(opts.signal?.reason))),
          );
          signInOrgAdmin();
          render(<StructureTab />);
          await userEvent.click(within(await rowOf("service")).getByRole("button", { name: "Retire service" }));
          const dialog = await screen.findByRole("dialog", { name: "Retire service?" });
          await userEvent.click(within(dialog).getByRole("button", { name: "Retire service and its subtype" }));
          await waitFor(() => expect(within(dialog).getByRole("status")).toHaveTextContent("Checking reach…"));
          if (how === "Cancel") await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
          else await userEvent.keyboard("{Escape}");
          await waitFor(() => expect(screen.queryByRole("dialog", { name: "Retire service?" })).toBeNull());
          expect(vi.mocked(api.planOntology).mock.calls[0][2]?.signal?.aborted).toBe(true);
          const status = screen.getAllByRole("status").find((el) => el.closest(".max-w-4xl"));
          await waitFor(() => expect(status).not.toHaveTextContent("Checking reach…"));
          expect(confirmAction).not.toHaveBeenCalled();
          expect(api.applyOntology).not.toHaveBeenCalled();
          expect(toast).not.toHaveBeenCalled();
          expect(toastError).not.toHaveBeenCalled();
        },
      );

      // Fails if Accept {parent} too asks the namespace's confirm, which names no reach,
      // applies before the plan's reach is confirmed, or says nothing while it is checked.
      it("accepts a pending subtype with its parent type once the plan's reach is confirmed", async () => {
        typeTree("pending");
        const plan = held<api.OntologyPlan>();
        vi.mocked(api.planOntology).mockReturnValueOnce(plan.promise);
        signInOrgAdmin();
        render(<StructureTab />);
        const accept = await screen.findByRole("button", {
          name: "Accept service too, the parent type of microservice",
        });
        const row = must(accept.closest("li"), "the row of microservice");
        await userEvent.click(accept);
        const status = screen.getAllByRole("status").find((el) => el.closest(".max-w-4xl"));
        await waitFor(() => expect(status).toHaveTextContent("Checking reach…"));
        expect(within(row).getByRole("button", { name: "Checking reach…" })).toHaveAttribute("aria-busy", "true");
        plan.answer({ rows: [], totals: {}, plan_sha256: "x", expect: [], reach });
        await waitFor(() => expect(toast).toHaveBeenCalledWith("Accepted service and microservice.", "ok"));
        expect(status).not.toHaveTextContent("Checking reach…");
        expect(asked()).toEqual([
          {
            title: "Accept service and microservice for 14 namespaces?",
            message: "Copied in payments.",
            confirmLabel: "Accept",
          },
        ]);
      });

      /** Each multi-term org action: its terms as listed, exported and planned; its press; the
       *  sentence of a failed read of its reach; and the lead-in of its own failure. */
      const multiTerm: [string, () => void, () => Promise<void>, string, string][] = [
        [
          "Accept all",
          () => pendingStarter(),
          async () => {
            await userEvent.click(await screen.findByRole("button", { name: "Accept all 2 terms from engineering@1" }));
          },
          "Could not check where the terms from engineering@1 reach. Nothing was accepted.",
          "Could not accept the terms from engineering@1",
        ],
        [
          "the parent-type dialog's action",
          () => typeTree(),
          async () => {
            await userEvent.click(within(await rowOf("service")).getByRole("button", { name: "Retire service" }));
            const dialog = await screen.findByRole("dialog", { name: "Retire service?" });
            await userEvent.click(within(dialog).getByRole("button", { name: "Retire service and its subtype" }));
          },
          "Could not check where service and its subtype reach. Nothing was saved.",
          "Couldn't change service",
        ],
        [
          "Accept service too",
          () => typeTree("pending"),
          async () => {
            await userEvent.click(
              await screen.findByRole("button", { name: "Accept service too, the parent type of microservice" }),
            );
          },
          "Could not check where service and microservice reach. Nothing was saved.",
          "Couldn't change microservice",
        ],
      ];

      // Fails if a multi-term org action whose export or plan, the read of its reach, failed
      // short of a refusal says the change may have been saved, though only they were sent,
      // names fewer terms than the plan covers, asks or writes after it, or offers a Retry
      // beside the action's own control.
      it.each(
        multiTerm.flatMap(([action, ...rest]) =>
          (["export", "plan"] as const).map((read) => [action, read, ...rest] as const),
        ),
      )(
        "says nothing was saved when %s fails at its %s, the read of its reach",
        async (_a, read, setup, press, said) => {
          setup();
          vi.mocked(read === "export" ? api.exportOntology : api.planOntology).mockRejectedValueOnce(lost);
          signInOrgAdmin();
          render(<StructureTab />);
          await press();
          await waitFor(() =>
            expect(toastErrorLine).toHaveBeenCalledWith(`${said} Lost connection to Loom.`, lost, undefined),
          );
          expect(toastError).not.toHaveBeenCalled();
          expect(confirmAction).not.toHaveBeenCalled();
          expect(api.applyOntology).not.toHaveBeenCalled();
        },
      );

      // Fails if a multi-term org action whose apply failed once its reach was confirmed says
      // nothing was saved: the apply was sent, and may have been.
      it.each(multiTerm)(
        "keeps the change's own failure when the apply of %s fails",
        async (_a, setup, press, _r, lead) => {
          setup();
          vi.mocked(api.applyOntology).mockRejectedValueOnce(lost);
          signInOrgAdmin();
          render(<StructureTab />);
          await press();
          await waitFor(() => expect(toastError).toHaveBeenCalledWith(lead, lost));
          expect(toastErrorLine).not.toHaveBeenCalled();
          expect(confirmAction).toHaveBeenCalledTimes(1);
          expect(api.applyOntology).toHaveBeenCalledTimes(1);
        },
      );

      // Fails if Accept all words a refusal of its plan, which the apply would meet too, as a
      // reach it could not read; or if the lead-in ends with a full stop before the failure's
      // colon.
      it("says the change's own failure when the plan of Accept all is refused", async () => {
        const rolloutIncomplete = new ApiError({
          status: 503,
          code: "OVERLOADED",
          message: "rollout incomplete",
          detail: { reason: "rollout_incomplete" },
        });
        pendingStarter();
        vi.mocked(api.planOntology).mockRejectedValueOnce(rolloutIncomplete);
        signInOrgAdmin();
        render(<StructureTab />);
        await userEvent.click(await screen.findByRole("button", { name: "Accept all 2 terms from engineering@1" }));
        await waitFor(() =>
          expect(toastError).toHaveBeenCalledWith("Could not accept the terms from engineering@1", rolloutIncomplete),
        );
        expect(toastErrorLine).not.toHaveBeenCalled();
        expect(confirmAction).not.toHaveBeenCalled();
        expect(api.applyOntology).not.toHaveBeenCalled();
      });
    });
  });

  describe("verbs outside the vocabulary", () => {
    const verbs = { verbs: [{ stored: "manag_by", facts: 12, memories: 9 }], truncated: true, stored_forms: {} };
    afterEach(() => vi.mocked(api.ontologyVerbs).mockResolvedValue({ verbs: [], truncated: false, stored_forms: {} }));

    it("lists an admin the verbs facts store outside the vocabulary, and adds a relation for one", async () => {
      vi.mocked(api.ontologyVerbs).mockResolvedValue(verbs);
      signIn("admin");
      render(<StructureTab />);
      const panel = await screen.findByRole("region", { name: "Verbs in facts but not in the vocabulary" });
      expect(await within(panel).findByText("manag_by: 12 facts in 9 memories")).toBeInTheDocument();
      expect(panel).toHaveTextContent("More verbs are outside the vocabulary.");
      expect(api.ontologyVerbs).toHaveBeenCalledWith(expect.objectContaining(scope), { limit: 5 }, expect.anything());
      await userEvent.click(within(panel).getByRole("button", { name: "Add term for manag_by" }));
      const dialog = await screen.findByRole("dialog", { name: "Add term" });
      expect(dialog).toHaveTextContent("Facts store this verb as manag_by");
    });

    it("shows nothing when no verb is outside the vocabulary, and nothing to a viewer", async () => {
      signIn("admin");
      const { unmount } = render(<StructureTab />);
      await waitFor(() => expect(api.ontologyVerbs).toHaveBeenCalled());
      expect(screen.queryByRole("region", { name: "Verbs in facts but not in the vocabulary" })).toBeNull();
      unmount();
      vi.mocked(api.ontologyVerbs).mockClear();
      signIn("viewer");
      render(<StructureTab />);
      await rowOf("works_at");
      expect(api.ontologyVerbs).not.toHaveBeenCalled();
    });

    it("says a failed read with Retry, which reads again", async () => {
      vi.mocked(api.ontologyVerbs).mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce(verbs);
      signIn("admin");
      render(<StructureTab />);
      const panel = await screen.findByRole("region", { name: "Verbs in facts but not in the vocabulary" });
      expect(await within(panel).findByText("Could not read the verbs in facts.")).toBeInTheDocument();
      await userEvent.click(within(panel).getByRole("button", { name: "Retry" }));
      expect(await within(panel).findByText("manag_by: 12 facts in 9 memories")).toBeInTheDocument();
    });
  });

  describe("entity kinds", () => {
    const spec: api.EntitySpec = {
      key_pattern: "[a-z]+",
      names: [],
      match_keys: [{ name: "owner_email", contact: true }],
      context: ["team"],
      identity_attributes: [],
      tie_rule: { context: null, window_s: 0 },
      suggest_min_score: 0.8,
      person: true,
    };

    it("offers an admin Add entity kind on a type without a spec and Edit on one with a spec", async () => {
      listed(term("entity_type", "host"), term("entity_type", "person", { entity: spec }));
      signIn("admin");
      render(<StructureTab />);
      const host = await rowOf("host");
      expect(within(host).queryByText("Entity kind")).toBeNull();
      await userEvent.click(within(host).getByRole("button", { name: "Actions for host" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Add entity kind" }));
      const empty = await screen.findByRole("dialog", { name: "Add entity kind: host" });
      expect(within(empty).getByLabelText("Key pattern (RE2, matched in full)")).toHaveValue("");
      await userEvent.click(within(empty).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      const person = await rowOf("person");
      expect(within(person).getByText("Entity kind")).toBeInTheDocument();
      expect(person).toHaveTextContent("Key [a-z]+ · match keys owner_email (contact) · context team");
      await userEvent.click(within(person).getByRole("button", { name: "Actions for person" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Edit entity kind" }));
      const filled = await screen.findByRole("dialog", { name: "Edit entity kind: person" });
      expect(within(filled).getByLabelText("Key pattern (RE2, matched in full)")).toHaveValue("[a-z]+");
    });

    it("shows a viewer the badge and summary, and the action unavailable with the admin reason", async () => {
      listed(term("entity_type", "person", { entity: spec }));
      signIn("viewer");
      render(<StructureTab />);
      const person = await rowOf("person");
      expect(within(person).getByText("Entity kind")).toBeInTheDocument();
      await userEvent.click(within(person).getByRole("button", { name: "Actions for person" }));
      const item = await screen.findByRole("menuitem", { name: "Edit entity kind" });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAccessibleDescription("Needs admin on team. An admin of it can grant that.");
      await userEvent.click(item);
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("offers no entity kind on a type no entity address can name, and says why", async () => {
      listed(term("entity_type", "Build Host"));
      signIn("admin");
      render(<StructureTab />);
      const row = await rowOf("Build Host");
      await userEvent.click(within(row).getByRole("button", { name: "Actions for Build Host" }));
      const item = await screen.findByRole("menuitem", { name: "Add entity kind" });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAccessibleDescription(
        "Only a type named in lower-case letters, digits and underscores, starting with a letter, can be an entity kind.",
      );
      await userEvent.click(item);
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("re-registers a type's status without sending its spec", async () => {
      listed(term("entity_type", "person", { entity: spec }));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Retire person" }));
      await waitFor(() => expect(api.registerOntologyTerm).toHaveBeenCalled());
      const [, , changes] = vi.mocked(api.registerOntologyTerm).mock.calls[0];
      expect(changes).toEqual({ status: "tombstoned" });
    });
  });

  describe("possibly stale terms", () => {
    const SHA = "3f2a9c1e0b7d55aa11bb22cc33dd44ee55ff6677";
    /** A ref as the list serves it: current, never confirmed, unless `extra` says otherwise. */
    const ref = (path: string, extra: Partial<OntologyRef> = {}): OntologyRef => ({
      ref: `acme/app:${path}`,
      declared: `0a1b2c3d4e:${path}`,
      state: "current",
      now: "",
      change: "",
      commit: "",
      signature_before: "",
      signature_now: "",
      members_before: [],
      members_now: [],
      confirmed_by: "",
      confirmed_at: null,
      confirmed_note: "",
      ...extra,
    });
    const changedRef = ref("src/customer.py#Customer.charge", {
      state: "changed",
      change: "signature",
      commit: SHA,
      signature_before: "def charge(self, cents)",
      signature_now: "def charge(self, cents, currency)",
    });
    const renamedRef = ref("src/invoice.py#Invoice", {
      state: "renamed",
      now: "acme/app:src/bill.py#Bill",
      commit: SHA,
    });
    /** An accepted term flagged possibly stale by `refs`. */
    const stale = (name: string, refs: OntologyRef[] = [changedRef], extra: Partial<OntologyEntry> = {}) =>
      term("entity_type", name, {
        code_refs: refs.map((r) => r.ref),
        code_refs_declared: refs.map((r) => r.declared),
        refs,
        possibly_stale: true,
        ...extra,
      });
    const whatChanged = (name: string) => screen.getByRole("button", { name: `What changed in ${name}` });
    /** Whether a status line on the page says `text`. */
    const says = (text: string) => screen.getAllByRole("status").some((s) => s.textContent?.includes(text));
    const answer = (cleared: number) => ({
      confirmed: true,
      commits: [SHA],
      cleared,
      refs: [
        ref("src/customer.py#Customer.charge", { confirmed_by: "ana@acme.com", confirmed_at: "2026-12-01T10:00:00Z" }),
      ],
    });

    it("badges a possibly stale term and lists it under its own filter, which the address keeps without a history entry", async () => {
      listed(stale("Customer"), term("entity_type", "Plan"), term("relation_verb", "works_at", { status: "pending" }));
      signIn("admin");
      render(<StructureTab />);
      const row = await rowOf("Customer");
      expect(within(row).getByText("Possibly stale")).toBeInTheDocument();
      expect(within(await rowOf("Plan")).queryByText("Possibly stale")).toBeNull();
      // Closed under the default filter: a reviewer opens what changed.
      expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "false");
      expect(within(row).queryByRole("button", { name: "Still accurate: Customer" })).toBeNull();
      const length = window.history.length;
      await pick("Possibly stale (1)");
      await waitFor(() => expect(screen.queryByRole("button", { name: "Edit Plan" })).toBeNull());
      expect(screen.queryByRole("button", { name: "Edit works_at" })).toBeNull();
      expect(window.location.search).toBe("?filter=stale");
      expect(window.history.length).toBe(length);
      // Open under its filter.
      expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByRole("button", { name: "Still accurate: Customer" })).toBeInTheDocument();
      await userEvent.click(whatChanged("Customer"));
      expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "false");
      expect(whatChanged("Customer")).not.toHaveAttribute("aria-controls");
    });

    it("says the possibly stale filter is empty", async () => {
      window.history.replaceState(null, "", "/?filter=stale");
      signIn("admin");
      render(<StructureTab />);
      expect(await screen.findByText("No possibly stale term.")).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "Possibly stale (0)" })).toBeChecked();
    });

    it("shows each chip's state and where its code is now, a current chip with neither, and the last confirmation", async () => {
      const kept = ref("src/plan.py#Plan", {
        confirmed_by: "bo@acme.com",
        confirmed_at: "2026-01-02T10:00:00Z",
        confirmed_note: "still the plan",
      });
      listed(stale("Customer", [changedRef, renamedRef, kept]));
      signIn("viewer");
      render(<StructureTab />);
      const row = await rowOf("Customer");
      const refs = within(within(row).getByRole("list", { name: "Code refs" })).getAllByRole("listitem");
      expect(refs.map((r) => r.textContent)).toEqual([
        "acme/app·src/customer.py·Customer.charge·Changed · signature change",
        "acme/app·src/invoice.py·Invoice→now atsrc/bill.py·Bill·Renamed",
        "acme/app·src/plan.py·Plan",
      ]);
      expect(within(row).getByText(/^Last confirmed by bo@acme\.com, .+: still the plan$/)).toBeInTheDocument();
    });

    it("leaves Still accurate unavailable to a viewer, with the role it needs", async () => {
      window.history.replaceState(null, "", "/?filter=stale");
      listed(stale("Customer"));
      signIn("viewer");
      render(<StructureTab />);
      const still = await screen.findByRole("button", { name: "Still accurate: Customer" });
      expect(still).toHaveAttribute("aria-disabled", "true");
      expect(still).toHaveAccessibleDescription("Needs admin on team. An admin of it can grant that.");
    });

    // Fails if the confirmation reads the list again before its sentence is read, the status
    // line spells out a sha, or the sentence goes before another status takes its place.
    it("says a confirmation in the status line and the row, which keeps it until the next action reads the list", async () => {
      window.history.replaceState(null, "", "/?filter=stale");
      listed(stale("Customer"), stale("Order"));
      vi.mocked(api.confirmOntology).mockResolvedValueOnce(answer(2));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Still accurate: Customer" }));
      const reads = vi.mocked(api.listOntology).mock.calls.length;
      await userEvent.click(screen.getByRole("button", { name: "Confirm Customer" }));
      await waitFor(() => expect(says("Confirmed Customer (2 refs).")).toBe(true));
      expect(says("3f2a9c1e0b7d")).toBe(false);
      expect(vi.mocked(api.confirmOntology).mock.calls[0].slice(1)).toEqual([
        expect.objectContaining({ name: "Customer" }),
        [SHA],
        "",
        { onBusy: expect.any(Function), onRetry: expect.any(Function), signal: expect.any(AbortSignal) },
      ]);
      const row = await rowOf("Customer");
      const sentence = within(row).getByText("Confirmed Customer (2 refs).");
      expect(sentence).toHaveFocus();
      expect(within(row).getByText("Commits read: 3f2a9c1e0b7d")).toBeInTheDocument();
      // The count and the badge follow at once; the row stays until the list is read again.
      expect(screen.getByRole("radio", { name: "Possibly stale (1)" })).toBeChecked();
      expect(within(row).queryByText("Possibly stale")).toBeNull();
      expect(within(row).queryByRole("button", { name: "What changed in Customer" })).toBeNull();
      expect(api.listOntology).toHaveBeenCalledTimes(reads);
      listed(term("entity_type", "Customer"), stale("Order"));
      await userEvent.type(screen.getByLabelText("Find a term"), "o");
      await waitFor(() => expect(api.listOntology).toHaveBeenCalledTimes(reads + 1));
      await waitFor(() => expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull());
      // Still said after the re-read: no status of Find's own replaces it.
      expect(says("Confirmed Customer (2 refs).")).toBe(true);
      // Find that empties the list says so in its place.
      await userEvent.type(screen.getByLabelText("Find a term"), "x");
      await waitFor(() => expect(says("No term matches ox.")).toBe(true));
      expect(says("Confirmed Customer")).toBe(false);
    });

    // Fails if a term with nothing left to confirm loses its panel, and the focus on Confirm,
    // to a re-read before the outcome is said.
    it("keeps the row of a term with nothing left to confirm, saying so with the focus on it", async () => {
      listed(stale("Customer"), term("entity_type", "Plan"));
      const nothing = { confirmed: false, commits: [], cleared: 0, refs: [ref("src/customer.py#Customer.charge")] };
      vi.mocked(api.confirmOntology).mockResolvedValueOnce(nothing);
      signIn("admin");
      render(<StructureTab />);
      await rowOf("Customer");
      await userEvent.click(whatChanged("Customer"));
      await userEvent.click(screen.getByRole("button", { name: "Still accurate: Customer" }));
      const reads = vi.mocked(api.listOntology).mock.calls.length;
      await userEvent.click(screen.getByRole("button", { name: "Confirm Customer" }));
      const row = await rowOf("Customer");
      const sentence = "Customer is not flagged any more; nothing to confirm.";
      await waitFor(() => expect(within(row).getByText(sentence)).toHaveFocus());
      expect(says(sentence)).toBe(true);
      expect(within(row).queryByText("Possibly stale")).toBeNull();
      expect(within(row).queryByText(/^Commits read/)).toBeNull();
      expect(api.listOntology).toHaveBeenCalledTimes(reads);
    });

    // Fails if a refusal whose re-read finds the term settled by someone else drops the
    // focus to the page with the panel it was in.
    it("hands the focus to the row when a refusal's re-read no longer flags the term", async () => {
      listed(stale("Customer"), term("entity_type", "Plan"));
      vi.mocked(api.confirmOntology).mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "PRECONDITION_FAILED",
          message: "Not confirmed: a ref changed at a commit you did not read.",
          detail: { reason: "ontology_changed_since_seen", unseen: [] },
        }),
      );
      signIn("admin");
      render(<StructureTab />);
      await rowOf("Customer");
      await userEvent.click(whatChanged("Customer"));
      await userEvent.click(screen.getByRole("button", { name: "Still accurate: Customer" }));
      // Another admin confirmed the term before the re-read.
      listed(term("entity_type", "Customer"), term("entity_type", "Plan"));
      await userEvent.click(screen.getByRole("button", { name: "Confirm Customer" }));
      await waitFor(() => expect(screen.queryByRole("button", { name: "What changed in Customer" })).toBeNull());
      expect(screen.getByRole("button", { name: "Edit Customer" })).toHaveFocus();
    });

    it("says one ref confirmed in the singular", async () => {
      window.history.replaceState(null, "", "/?filter=stale");
      listed(stale("Customer"));
      vi.mocked(api.confirmOntology).mockResolvedValueOnce(answer(1));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Still accurate: Customer" }));
      await userEvent.click(screen.getByRole("button", { name: "Confirm Customer" }));
      await waitFor(() => expect(says("Confirmed Customer (1 ref).")).toBe(true));
    });

    // Fails if an answer that comes after its panel closed is dropped: the server may have
    // confirmed the term, and the badge, the count and the status line would not say so. The
    // person has moved on, so the row takes no sentence and the focus no new place.
    it.each([
      [
        "What changed",
        () => userEvent.click(whatChanged("Customer")),
        () => screen.getByRole("button", { name: "Edit Customer" }),
      ],
      [
        "Find",
        () => userEvent.type(screen.getByLabelText("Find a term"), "Order"),
        () => screen.getByLabelText("Find a term"),
      ],
    ])("follows a confirmation answered after %s closed its panel", async (_, close, focused) => {
      listed(stale("Customer"), stale("Order"));
      let land: (a: ReturnType<typeof answer>) => void = () => {};
      vi.mocked(api.confirmOntology).mockImplementationOnce(() => new Promise((done) => (land = done)));
      signIn("admin");
      render(<StructureTab />);
      await rowOf("Customer");
      await userEvent.click(whatChanged("Customer"));
      await userEvent.click(screen.getByRole("button", { name: "Still accurate: Customer" }));
      await userEvent.click(screen.getByRole("button", { name: "Confirm Customer" }));
      await close();
      expect(screen.queryByRole("button", { name: "Confirm Customer" })).toBeNull();
      const reads = vi.mocked(api.listOntology).mock.calls.length;
      listed(term("entity_type", "Customer"), stale("Order"));
      await act(async () => land(answer(2)));
      await waitFor(() => expect(says("Confirmed Customer (2 refs).")).toBe(true));
      expect(screen.getByRole("radio", { name: "Possibly stale (1)" })).toBeInTheDocument();
      // Read again now: the action that would read it came before the answer.
      await waitFor(() => expect(api.listOntology).toHaveBeenCalledTimes(reads + 1));
      expect(document.querySelector("[data-settled]")).toBeNull();
      expect(focused()).toHaveFocus();
    });

    it("under Possibly stale, moves the focus to the next row as rows leave, then to the filter", async () => {
      window.history.replaceState(null, "", "/?filter=stale");
      const [a, b] = [stale("Alpha"), stale("Beta")];
      vi.mocked(api.listOntology)
        .mockResolvedValueOnce(vocabulary(a, b))
        .mockResolvedValueOnce(vocabulary(b))
        .mockResolvedValueOnce(vocabulary());
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Retire Alpha" }));
      await waitFor(() => expect(screen.getByRole("button", { name: "Edit Beta" })).toHaveFocus());
      await userEvent.click(screen.getByRole("button", { name: "Retire Beta" }));
      await waitFor(() => expect(screen.getByRole("radio", { name: "Possibly stale (0)" })).toHaveFocus());
    });

    it("opens only the linked term under the default filter and keeps a manual close", async () => {
      listed(stale("Customer"), stale("Order"));
      window.history.replaceState(null, "", "/?tab=structure&term=entity_type%2FCustomer");
      signIn("admin");
      render(<StructureTab />);
      await waitFor(() => expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "true"));
      expect(whatChanged("Order")).toHaveAttribute("aria-expanded", "false");
      await userEvent.click(whatChanged("Customer"));
      await pick("Possibly stale (2)");
      expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "false");
      expect(whatChanged("Order")).toHaveAttribute("aria-expanded", "true");
    });

    // Fails if a worklist link keeps an Origin that hides its term: the row is never drawn.
    it("opens a worklist link under All when the Origin hides its term", async () => {
      listed(stale("Customer"), term("relation_verb", "blocks", { origin: "seed", sha256: "absent" }));
      window.history.replaceState(null, "", "/?tab=structure&origin=seed&term=entity_type%2FCustomer");
      signIn("admin");
      render(<StructureTab />);
      await waitFor(() => expect(screen.getByRole("button", { name: "Edit Customer" })).toHaveFocus());
      expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByLabelText("Origin")).toHaveTextContent("All");
      expect(window.location.search).toBe("?tab=structure");
    });

    // Fails if a worklist link lands on a term past Show more without drawing it, or a reload
    // of the address it leaves moves the focus again.
    it("opens a worklist link at its term past Show more, with what changed open and the focus on it, then drops the term", async () => {
      // Refs with no diff to draw: 60 open panels stay quick to render.
      const light = [ref("src/t.py", { state: "changed", change: "columns" })];
      listed(...Array.from({ length: 60 }, (_, i) => stale(`T${String(i).padStart(2, "0")}`, light)));
      window.history.replaceState(null, "", "/?tab=structure&filter=stale&term=entity_type%2FT55");
      const length = window.history.length;
      signIn("admin");
      render(<StructureTab />);
      await waitFor(() => expect(screen.getByRole("button", { name: "Edit T55" })).toHaveFocus());
      expect(screen.getByRole("button", { name: "Edit T55" })).toHaveAttribute("tabindex", "0");
      expect(whatChanged("T55")).toHaveAttribute("aria-expanded", "true");
      expect(window.location.search).toBe("?tab=structure&filter=stale");
      expect(window.history.length).toBe(length);
      cleanup();
      render(<StructureTab />);
      expect(await openButton("T00")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit T55" })).toBeNull();
      expect(document.activeElement).toBe(document.body);
      // Two renders of 50 open panels.
    }, 15_000);

    // Fails if a worklist link that arrives on an open tab decides on the list read before it,
    // where a term flagged since reads as no longer stale, or if the arrival the shell runs on
    // a navigation stops waiting for the row and focuses the page heading.
    it("reads the list again for a worklist link that arrives on an open tab, and the arrival focuses the term's row", async () => {
      window.history.replaceState(null, "", "/?tab=structure&filter=stale");
      listed(term("entity_type", "Customer"), stale("Order"));
      signIn("admin");
      render(
        <main id="main">
          <h1>Settings</h1>
          <StructureTab />
        </main>,
      );
      expect(await openButton("Order")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit Customer" })).toBeNull();
      const reads = vi.mocked(api.listOntology).mock.calls.length;
      // Customer is flagged after the tab read the list; the worklist card links to it.
      listed(stale("Customer"), stale("Order"));
      act(() =>
        useStore.getState().navigate("setup", {
          query: { tab: "structure", term: "entity_type/Customer", filter: "stale" },
          arriveFocus: "term:entity_type/Customer",
        }),
      );
      // What the shell does on a navigation: the arrival waits for the row it names.
      act(() => arriveAt(null, useStore.getState().arriveFocus));
      await waitFor(() => expect(screen.getByRole("button", { name: "Edit Customer" })).toHaveFocus());
      expect(api.listOntology).toHaveBeenCalledTimes(reads + 1);
      expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByRole("radio", { name: "Possibly stale (2)" })).toBeChecked();
      expect(says("Customer is no longer possibly stale.")).toBe(false);
      expect([urlParam("term"), urlParam("filter")]).toEqual([null, "stale"]);
    });

    it("says a linked term is no longer possibly stale, and keeps the filter", async () => {
      listed(term("entity_type", "Customer"), stale("Order"));
      window.history.replaceState(null, "", "/?tab=structure&filter=stale&term=entity_type%2FCustomer");
      const length = window.history.length;
      signIn("admin");
      render(<StructureTab />);
      await waitFor(() => expect(says("Customer is no longer possibly stale.")).toBe(true));
      expect(window.location.search).toBe("?tab=structure&filter=stale");
      expect(window.history.length).toBe(length);
      expect(screen.getByRole("radio", { name: "Possibly stale (1)" })).toBeChecked();
      expect(await openButton("Order")).toBeInTheDocument();
    });

    // Fails if a link is decided by one filter's rule under another: the term stays in the
    // address, and the row a later filter draws takes the focus from the radio just pressed.
    it("says a linked term its filter does not list, and leaves the focus where the next filter is picked", async () => {
      listed(term("entity_type", "Customer"));
      window.history.replaceState(null, "", "/?tab=structure&filter=retired&term=entity_type%2FCustomer");
      signIn("admin");
      render(<StructureTab />);
      await waitFor(() => expect(says("Customer is not under Retired, rejected and hidden.")).toBe(true));
      expect(window.location.search).toBe("?tab=structure&filter=retired");
      await pick("Accepted and pending");
      expect(await openButton("Customer")).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "Accepted and pending" })).toHaveFocus();
    });

    it("opens what changed after a save that leaves the term possibly stale, with the focus on Still accurate", async () => {
      const customer = stale("Customer", [changedRef], { description: "A paying account." });
      listed(customer);
      vi.mocked(api.registerOntologyTerm).mockResolvedValueOnce({ registered: true, entry: customer });
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await openButton("Customer"));
      const dialog = await screen.findByRole("dialog", { name: "Entity type Customer" });
      await userEvent.type(within(dialog).getByLabelText("Description"), " Monthly.");
      await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await waitFor(() => expect(screen.getByRole("button", { name: "Still accurate: Customer" })).toHaveFocus());
      expect(whatChanged("Customer")).toHaveAttribute("aria-expanded", "true");
    });
  });

  describe("a decision relation", () => {
    const RESERVED = "Links under this name are written only by Loom, from decision lineage.";
    const SHADOWED =
      "This namespace keeps its own copy of the supersedes relation's fields, which links no longer use. Register it under another name, point source profiles and schemas at that name, then drop the copy from the row's menu.";
    // As the server lists one the namespace stores no row of.
    const decision = (name: string, inverse: string, extra: Partial<OntologyEntry> = {}) =>
      term("relation_verb", name, {
        ...api.RELATION_DEFAULTS,
        origin: "seed",
        inverse,
        created_by: "",
        updated_at: "1970-01-01T00:00:00Z",
        reserved: true,
        memory_facts: false,
        sha256: "absent",
        ...extra,
      });
    // The namespace's row of the name, kept from before it was reserved: a copy of relation
    // fields links ignore, which memory facts use; listed with the row's digest.
    const ROW = "d".repeat(64);
    const copied: Partial<OntologyEntry> = {
      shadowed: true,
      copy_of: "seed",
      memory_facts: true,
      memory_facts_own: true,
      sha256: ROW,
      created_by: "ana@acme.com",
    };
    const rowWith = async (text: string) => must((await screen.findByText(text)).closest("li"), `the row of ${text}`);
    const items = async (name: string) => {
      await userEvent.click(await screen.findByRole("button", { name: `Actions for ${name}` }));
      return within(await screen.findByRole("menu"))
        .getAllByRole("menuitem")
        .map((i) => i.textContent);
    };

    it("is Loom's: the Seed badge and its inverse, no edit, no status change, and only its memory-facts use in the menu", async () => {
      listed(decision("revises", "revised_by"));
      signIn("admin");
      const { container } = render(<StructureTab />);
      const row = await rowWith(RESERVED);
      expect(within(row).getByText("Seed")).toBeInTheDocument();
      expect(within(row).getByText("inverse revised_by")).toBeInTheDocument();
      expect(within(row).getByText("—")).toBeInTheDocument();
      expect(
        within(row)
          .getAllByRole("button")
          .map((b) => b.getAttribute("aria-label")),
      ).toEqual(["Actions for revises"]);
      expect(screen.queryByRole("button", { name: "Edit revises" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Retire revises" })).toBeNull();
      expect(await axeViolations(container)).toEqual([]);
      expect(await items("revises")).toEqual(["Use for memory facts"]);
    });

    // Fails if a decision relation's row reads unused after Use, or a change sends a digest
    // other than the row's, which the server refuses as moved.
    it("stops memory-facts use of the namespace's row of its name, over the row's digest", async () => {
      const used = decision("supersedes", "superseded_by", { memory_facts: true, memory_facts_own: true, sha256: ROW });
      const stopped = decision("supersedes", "superseded_by", { memory_facts_own: true, sha256: "e".repeat(64) });
      listed(used);
      vi.mocked(api.setInherited).mockResolvedValueOnce({
        entry: stopped,
        previous: used,
        written: true,
        consequence: "supersedes is no longer used for memory facts in team.",
        folds: [],
      });
      signIn("admin");
      render(<StructureTab />);
      const row = await rowWith(RESERVED);
      expect(row).toHaveTextContent("Used for memory facts");
      expect(within(row).queryByText("—")).toBeNull();
      expect(await items("supersedes")).toEqual(["Stop using for memory facts"]);
      await userEvent.click(screen.getByRole("menuitem", { name: "Stop using for memory facts" }));
      await waitFor(() =>
        expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([used, "stop_using_for_memory_facts"]),
      );
      expect(vi.mocked(api.setInherited).mock.lastCall?.[1].sha256).toBe(ROW);
    });

    // Fails if an Undo refused as moved on a decision relation's row, which has no open
    // button, leaves the focus anywhere but on the row's menu button, or, when the row is
    // not drawn (here the re-read leaves it out, as a Show more cut can), on the row drawn
    // where it was.
    it.each([
      ["the row's menu button", true, "Actions for supersedes"],
      ["the row drawn where it was", false, "Edit Order"],
    ])("gives the focus of an Undo refused as moved to %s", async (_, drawn, focused) => {
      const used = decision("supersedes", "superseded_by", { memory_facts: true, memory_facts_own: true, sha256: ROW });
      const stopped = decision("supersedes", "superseded_by", { memory_facts_own: true, sha256: "e".repeat(64) });
      const [account, order] = [term("entity_type", "Account"), term("entity_type", "Order")];
      listed(account, used, order);
      vi.mocked(api.setInherited)
        .mockResolvedValueOnce({
          entry: stopped,
          previous: used,
          written: true,
          consequence: "supersedes is no longer used for memory facts in team.",
          folds: [],
        })
        .mockRejectedValueOnce(
          new ApiError({
            status: 409,
            code: "PRECONDITION_FAILED",
            message: "moved",
            detail: { reason: "ontology_entry_moved", changed_by: "bob@acme.com", changed_at: "" },
          }),
        );
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
      // The read after the change.
      listed(...(drawn ? [account, stopped, order] : [account, order]));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Stop using for memory facts" }));
      const done = "supersedes is no longer used for memory facts in team.";
      await waitFor(() => expect(toast).toHaveBeenCalledWith(done, "ok", expect.anything()));
      await waitFor(() =>
        expect(screen.queryAllByRole("button", { name: "Actions for supersedes" })).toHaveLength(drawn ? 1 : 0),
      );
      // The toast leaves as its Undo runs.
      (document.activeElement as HTMLElement | null)?.blur();
      toastAction(done).run();
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^bob@acme.com changed supersedes/), "info"),
      );
      expect(screen.getByRole("button", { name: focused })).toHaveFocus();
    });

    // Fails if a decision relation's row an earlier build retired cannot be shown, or its
    // show offers an Undo, a hide the server refuses.
    it("shows the namespace's retired row of its name again, with no Undo", async () => {
      const hidden = decision("restates", "restated_by", { status: "tombstoned", hidden: true, sha256: ROW });
      const shown = decision("restates", "restated_by", { memory_facts: true, memory_facts_own: true });
      listed(hidden);
      vi.mocked(api.setInherited).mockResolvedValueOnce({
        entry: shown,
        previous: hidden,
        written: true,
        consequence: "restates applies in team again, as it was before it was hidden.",
        folds: [],
      });
      signIn("admin");
      render(<StructureTab />);
      await pick("Retired, rejected and hidden");
      const row = await rowWith(RESERVED);
      expect(within(row).queryByRole("button", { name: "Actions for restates" })).toBeNull();
      await userEvent.click(within(row).getByRole("button", { name: "Show again: restates" }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith("restates applies in team again.", "ok", undefined));
      expect(vi.mocked(api.setInherited).mock.lastCall?.slice(1, 3)).toEqual([hidden, "show"]);
    });

    it("over the namespace's own row of its name says so, with a menu that drops its copy", async () => {
      listed(decision("supersedes", "superseded_by", copied));
      signIn("admin");
      render(<StructureTab />);
      const row = await rowWith(SHADOWED);
      expect(within(row).getByText(RESERVED)).toBeInTheDocument();
      expect(
        within(row)
          .getAllByRole("button")
          .map((b) => b.getAttribute("aria-label")),
      ).toEqual(["Actions for supersedes"]);
      expect(await items("supersedes")).toEqual(["Drop this namespace's copy", "Stop using for memory facts"]);
      const retire = screen.getByRole("menuitem", { name: "Drop this namespace's copy" });
      expect(retire.className).toMatch(/danger/);
    });

    it("keeps Drop listed for a writer, unavailable with the role it needs, and sends nothing", async () => {
      listed(decision("supersedes", "superseded_by", copied));
      signIn("writer");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
      const retire = await screen.findByRole("menuitem", { name: "Drop this namespace's copy" });
      expect(retire).toHaveAttribute("aria-disabled", "true");
      expect(retire).toHaveAccessibleDescription("Needs admin on team. An admin of it can grant that.");
      await userEvent.click(retire);
      expect(confirmAction).not.toHaveBeenCalled();
      expect(api.setInherited).not.toHaveBeenCalled();
    });

    it("sends nothing when the confirm is cancelled", async () => {
      vi.mocked(confirmAction).mockResolvedValueOnce(false);
      listed(decision("supersedes", "superseded_by", copied));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Drop this namespace's copy" }));
      await waitFor(() =>
        expect(confirmAction).toHaveBeenCalledWith({
          title: "Drop this namespace's copy of supersedes?",
          message: "Links already ignore it. The copy's description and memory-facts use stay in this namespace.",
          confirmLabel: "Follow the seed",
          danger: true,
        }),
      );
      expect(api.setInherited).not.toHaveBeenCalled();
    });

    it("drops the namespace's copy once confirmed over the row's digest, reads the list again and then shows the row without it", async () => {
      listed(decision("supersedes", "superseded_by", copied));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
      // The row keeps its memory-facts use; only the copy goes.
      listed(decision("supersedes", "superseded_by", { memory_facts: true, memory_facts_own: true, sha256: ROW }));
      const reads = vi.mocked(api.listOntology).mock.calls.length;
      await userEvent.click(await screen.findByRole("menuitem", { name: "Drop this namespace's copy" }));
      await waitFor(() =>
        expect(api.setInherited).toHaveBeenCalledWith(
          expect.objectContaining(scope),
          expect.objectContaining({ kind: "relation_verb", name: "supersedes", sha256: ROW }),
          "follow",
        ),
      );
      expect(toast).toHaveBeenCalledWith("Dropped this namespace's copy of supersedes", "ok");
      await waitFor(() => expect(screen.queryByText(SHADOWED)).toBeNull());
      expect(vi.mocked(api.listOntology).mock.calls.length).toBeGreaterThan(reads);
      expect(await items("supersedes")).toEqual(["Stop using for memory facts"]);
    });

    // Fails if Open in the name check opens the edit dialog for a decision relation, whose
    // save would store a memory verb the list never shows.
    it("brings a new name that is a decision relation to its row and opens no dialog for it", async () => {
      // A term of the namespace's own, so the page is past its first-run Add term.
      listed(decision("supersedes", "superseded_by"), term("entity_type", "customer"));
      signIn("admin");
      render(<StructureTab />);
      const row = await rowWith(RESERVED);
      await userEvent.click(screen.getByRole("button", { name: "Add term" }));
      const dialog = await screen.findByRole("dialog", { name: "Add term" });
      await userEvent.click(within(dialog).getByLabelText("Kind"));
      const kinds = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
      await userEvent.click(within(kinds).getByText("Relation"));
      await userEvent.type(within(dialog).getByLabelText("Name"), "supersedes");
      await userEvent.click(within(dialog).getByRole("button", { name: "Open supersedes" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await waitFor(() => expect(within(row).getByText("supersedes")).toHaveFocus());
      expect(api.registerOntologyTerm).not.toHaveBeenCalled();
    });

    it("says that links no longer use a namespace relation named as a decision relation's inverse", async () => {
      listed(
        decision("revises", "revised_by"),
        term("relation_verb", "revised_by", {
          ...api.RELATION_DEFAULTS,
          origin: "namespace",
          inverse: "amended_by",
          shadowed: true,
        }),
      );
      signIn("admin");
      render(<StructureTab />);
      const row = await rowOf("revised_by");
      expect(row).toHaveTextContent(
        "Links no longer use this relation: revised_by now spells one of Loom's decision relations. Register it under another name, point source profiles and schemas at that name, then retire this one.",
      );
      expect(within(row).queryByText(RESERVED)).toBeNull();
      expect(within(row).getByRole("button", { name: "Retire revised_by" })).toBeInTheDocument();
    });

    // Fails if a relation that lost only its inverse is told that links no longer use it,
    // and so to give up a name links still read.
    it("names the spelling a namespace relation lost to a decision relation, and keeps its edit", async () => {
      listed(
        decision("revises", "revised_by"),
        term("relation_verb", "amends", {
          ...api.RELATION_DEFAULTS,
          origin: "namespace",
          inverse: "revised_by",
          aliases: ["changes"],
          shadowed: true,
        }),
      );
      signIn("admin");
      render(<StructureTab />);
      const row = await rowOf("amends");
      expect(row).toHaveTextContent(
        "Links read revised_by as one of Loom's decision relations, not as this one. Edit this relation to give it another inverse or alias.",
      );
      expect(row).not.toHaveTextContent("Links no longer use this relation");
      expect(within(row).getByRole("button", { name: "Retire amends" })).toBeInTheDocument();
    });

    it("says who changed the row when the drop finds it changed, and reads the list again", async () => {
      vi.mocked(api.setInherited).mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "CONFLICT",
          message: "moved",
          detail: {
            reason: "ontology_entry_moved",
            current_sha256: "a".repeat(64),
            changed_by: "bob@acme.com",
            changed_at: "",
          },
        }),
      );
      listed(decision("supersedes", "superseded_by", copied));
      signIn("admin");
      render(<StructureTab />);
      const reads = vi.mocked(api.listOntology).mock.calls.length;
      await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Drop this namespace's copy" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^bob@acme.com changed supersedes/), "info"),
      );
      await waitFor(() => expect(vi.mocked(api.listOntology).mock.calls.length).toBeGreaterThan(reads));
      expect(toastError).not.toHaveBeenCalled();
    });

    it("says a server without the op does not support the drop yet", async () => {
      vi.mocked(api.setInherited).mockRejectedValueOnce(
        new ApiError({ status: 404, code: "UNKNOWN_OP", message: "no" }),
      );
      listed(decision("supersedes", "superseded_by", copied));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Drop this namespace's copy" }));
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(
          "This server does not support hiding, showing or following inherited terms yet; try again after its upgrade.",
          "info",
          undefined,
        ),
      );
      expect(toastError).not.toHaveBeenCalled();
    });

    it("says why the drop failed", async () => {
      const refused = new Error("refused");
      vi.mocked(api.setInherited).mockRejectedValueOnce(refused);
      listed(decision("supersedes", "superseded_by", copied));
      signIn("admin");
      render(<StructureTab />);
      await userEvent.click(await screen.findByRole("button", { name: "Actions for supersedes" }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Drop this namespace's copy" }));
      await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't change supersedes", refused, undefined));
      expect(toast).not.toHaveBeenCalled();
    });
  });
});

describe("StructureTab derived rules", () => {
  const rule = (name: string, path: api.DerivedStep[], extra: Partial<OntologyEntry> = {}) =>
    term("relation_verb", name, { derived: { path, project: "component" }, ...extra });
  const fixes: api.DerivedStep = { relation: "fixes", direction: "out", optional: false };
  const parent: api.DerivedStep = { relation: "parent_of", direction: "in", optional: true };
  const rules = (read: Partial<api.DerivedRulesRead>) =>
    vi.mocked(api.listDerivedRules).mockResolvedValue({ rules: [], relations: ["fixes"], maxPath: 3, ...read });

  it("lists each rule's path and facet, and says a rule past the limit is skipped", async () => {
    rules({ rules: [rule("fix_scope", [fixes, parent]), rule("long_way", [fixes, fixes, fixes])], maxPath: 2 });
    vi.mocked(api.listOntology).mockResolvedValue(vocabulary(rule("fix_scope", [fixes, parent])));
    signIn("viewer");
    render(<StructureTab />);
    const list = await screen.findByRole("list", { name: "Derived rules" });
    expect(within(list).getByText("fixes → parent_of (in, optional)")).toBeInTheDocument();
    expect(within(list).getAllByText("Facet: component")).toHaveLength(2);
    expect(within(list).getByText("Skipped: longer than this deployment's limit of 2 steps")).toBeInTheDocument();
    // A rule is not listed again as a term of the vocabulary.
    expect(screen.getAllByText("fix_scope")).toHaveLength(1);
    const admin = "Needs admin on team. An admin of it can grant that.";
    for (const name of ["Add rule", "Edit fix_scope", "Tombstone fix_scope"]) {
      const control = screen.getByRole("button", { name });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(admin);
    }
  });

  it("says when there is no rule yet, and offers Retry when the read fails", async () => {
    rules({});
    signIn("admin");
    render(<StructureTab />);
    expect(
      await screen.findByText(
        "No derived rule yet. A derived rule computes links at read from a path of stored relations.",
      ),
    ).toBeInTheDocument();
    cleanup();
    vi.mocked(api.listDerivedRules).mockRejectedValueOnce(new Error("down"));
    render(<StructureTab />);
    const failed = (await screen.findByText("Couldn't load derived rules")).closest("[role=alert]") as HTMLElement;
    await userEvent.click(within(failed).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.listDerivedRules).toHaveBeenCalledTimes(3));
  });

  it("tombstones a rule once confirmed", async () => {
    const stored = rule("fix_scope", [fixes]);
    rules({ rules: [stored] });
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Tombstone fix_scope" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Tombstone fix_scope?", message: "Reads stop returning its links." }),
    );
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(expect.objectContaining(scope), stored, {
        status: "tombstoned",
      }),
    );
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    vi.mocked(api.registerOntologyTerm).mockClear();
    await userEvent.click(screen.getByRole("button", { name: "Tombstone fix_scope" }));
    expect(api.registerOntologyTerm).not.toHaveBeenCalled();
  });

  it("opens the dialog to add a rule", async () => {
    rules({});
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Add rule" }));
    expect(await screen.findByRole("dialog", { name: "Add derived rule" })).toBeInTheDocument();
  });

  // Fails if a relation accepted in the vocabulary is missing from the Add rule dialog until
  // the page reloads.
  it("reads the relations a step may follow again after a vocabulary change", async () => {
    vi.mocked(api.listDerivedRules)
      .mockResolvedValueOnce({ rules: [], relations: ["fixes"], maxPath: 3 })
      .mockResolvedValue({ rules: [], relations: ["fixes", "works_at"], maxPath: 3 });
    vi.mocked(api.listOntology).mockResolvedValue(vocabulary(term("relation_verb", "works_at", { status: "pending" })));
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Accept works_at" }));
    await waitFor(() => expect(api.listDerivedRules).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole("button", { name: "Add rule" }));
    const dialog = await screen.findByRole("dialog", { name: "Add derived rule" });
    await userEvent.click(within(dialog).getByLabelText("Step 1 relation"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    expect(await within(options).findByText("works_at")).toBeInTheDocument();
  });
});
