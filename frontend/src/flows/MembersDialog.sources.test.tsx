/** The members dialog tells whoever can change the members what a change does to the
 *  documents the place's sources imported, and Remove's confirm on a person says a
 *  connected source they own stops. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "../test/rtl";
import * as api from "../api";
import * as sources from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { MembersDialog } from "./MembersDialog";

vi.mock("../api/knowledgeSources", () => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => false) }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listGrants: vi.fn(),
    listCollections: vi.fn(),
    revokeGrant: vi.fn(async () => ({})),
    // The real read unless a case holds it open.
    listMine: vi.fn(actual.listMine),
  };
});

const ORG = "acme";
const PLACE = "col-plans";
const at = "2026-09-17T14:50:28Z";
const grant = (subject: string, role = "writer") => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: "alice",
});
const ROWS = [
  grant("alice", "admin"),
  grant("carol"),
  grant("group:eng", "viewer"),
  grant("agent:ci"),
  grant("sa:deploy"),
  grant("everyone", "viewer"),
];

const source = (name: string, policy: string, credential_mode = "shared"): KnowledgeSource => ({
  name,
  kind: "gdrive",
  credential_mode,
  access: "namespace",
  access_rule: { reader_policy: policy },
  config: {},
  created_by: "",
  created_at: at,
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
});

const listed = (...rows: KnowledgeSource[]) =>
  vi.mocked(sources.listKnowledgeSources).mockResolvedValue({ enabled: true, sources: rows });

const WIDE = "Anyone you add can read every copy imported by handbook, whatever the provider permits.";
const STOPS =
  "Removing a person, or lowering them below writer, stops a connected source they own here and deletes its copies.";
const CONFIRM_STOPS = "If they own a connected source here, it stops and its copies are deleted.";
const NOT_READ = "The sources here were not read: this change may open imported documents.";
// What Remove says of carol without a source: the grant to everyone still lets her in.
const REVOKED = `Their grant here is revoked. Everyone in ${ORG} can still see it.`;

const dialog = (open = true, manage = true) => (
  <MembersDialog open={open} onOpenChange={() => {}} org={ORG} namespace={PLACE} label="Plans" manage={manage} />
);

/** The message Remove's confirm showed for `name`'s row. */
async function removeMessage(name: string): Promise<string> {
  vi.mocked(confirmAction).mockClear();
  fireEvent.click(screen.getByRole("button", { name }));
  await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
  return vi.mocked(confirmAction).mock.calls[0]?.[0].message ?? "";
}

beforeEach(() => {
  vi.clearAllMocks();
  invalidateShared();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: ORG, roles: [] }, myNamespaces: null });
  vi.mocked(api.listGrants).mockResolvedValue({ rows: ROWS } as never);
  vi.mocked(api.listCollections).mockResolvedValue({
    collections: [{ namespace: PLACE, parent: "", personal: false, role: "admin" }],
    next_cursor: null,
  });
});

describe("MembersDialog and the place's sources", () => {
  it("shows the note to a caller who can manage, above the add controls", async () => {
    listed(source("handbook", "collection_wide"));
    render(dialog());
    const note = await screen.findByText(WIDE);
    expect(sources.listKnowledgeSources).toHaveBeenCalledWith({ org: ORG, namespace: PLACE }, expect.anything());
    // Under the member rows, and above the add field once it opens.
    fireEvent.click(screen.getByRole("button", { name: "Add member" }));
    const field = await screen.findByLabelText(/to share with$/);
    const after = (a: Node, b: Node) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    expect(after(screen.getByText("carol"), note)).toBe(true);
    expect(after(note, field)).toBe(true);
  });

  it("reads no sources for a caller who cannot manage, and shows no note", async () => {
    listed(source("handbook", "collection_wide"));
    render(dialog(true, false));
    // The members are on screen, with Add member unavailable.
    await screen.findByText("carol");
    expect(screen.getByRole("button", { name: "Add member" })).toHaveAttribute("aria-disabled", "true");
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
    expect(screen.queryByText(WIDE)).toBeNull();
  });

  it("reads the sources again at each open", async () => {
    listed(source("handbook", "collection_wide"));
    const { rerender } = render(dialog());
    await screen.findByText(WIDE);
    rerender(dialog(false));
    listed(source("handbook", "collection_wide"), source("wiki", "collection_wide"));
    rerender(dialog());
    expect(
      await screen.findByText(
        "Anyone you add can read every copy imported by handbook and wiki, whatever the provider permits.",
      ),
    ).toBeInTheDocument();
    expect(sources.listKnowledgeSources).toHaveBeenCalledTimes(2);
  });

  it("says a connected source stops when its owner is removed or lowered", async () => {
    listed(source("handbook", "collection_wide"), source("mine", "owner_only", "connected"));
    const { unmount } = render(dialog());
    await screen.findByText(WIDE);
    expect(screen.getByText(STOPS)).toBeInTheDocument();
    unmount();
    // No connected source listed: the note is there, without the sentence.
    listed(source("handbook", "collection_wide"));
    render(dialog());
    await screen.findByText(WIDE);
    expect(screen.queryByText(STOPS)).toBeNull();
  });

  it("Remove's confirm on a person names the connected source", async () => {
    listed(source("mine", "owner_only", "connected"));
    render(dialog());
    await screen.findByText(STOPS);
    expect(await removeMessage("Remove carol")).toBe(`${REVOKED} ${CONFIRM_STOPS}`);
    // Only a signed-in person connects an account: a group, an agent, a service account
    // and the grant to everyone own no source.
    expect(await removeMessage("Remove group eng")).not.toContain("connected source");
    expect(await removeMessage("Remove agent ci")).not.toContain("connected source");
    expect(await removeMessage("Remove Deploy bot")).not.toContain("connected source");
    expect(await removeMessage(`Stop sharing with everyone in ${ORG}`)).not.toContain("connected source");
  });

  it("Remove's confirm says nothing of a source when none listed is connected", async () => {
    listed(source("handbook", "collection_wide"));
    render(dialog());
    await screen.findByText(WIDE);
    expect(await removeMessage("Remove carol")).toBe(REVOKED);
  });

  it("Remove's confirm names the connected source when the sources could not be read", async () => {
    vi.mocked(sources.listKnowledgeSources).mockRejectedValue(new Error("refused"));
    render(dialog());
    await screen.findByText(/could not be read/);
    expect(await removeMessage("Remove carol")).toBe(`${REVOKED} ${CONFIRM_STOPS}`);
    expect(await removeMessage("Remove agent ci")).not.toContain("connected source");
    // The dialog's own controls stay available.
    expect(screen.getByRole("button", { name: "Add member" })).not.toHaveAttribute("aria-disabled");
  });

  // An org admin's own token, which the gate admits to the ops that administer access on a
  // repository of its org, and to no other op there without a role.
  const asOrgAdmin = (...mine: api.MyNamespaceEntry[]) =>
    useStore.setState({
      whoami: { authenticated: true, subject: "olga", org: ORG, roles: ["ORG_ADMIN"], namespaces: [], reads_org: true },
      myNamespaces: Object.assign(mine, { token_roles_read: true }),
    });
  const repository = () => <MembersDialog open onOpenChange={() => {}} org={ORG} namespace="code-x" kind="code" />;

  // Fails if the sources are read on the strength of the grant ops: listing them administers
  // no access, and the server refuses a token that holds no role on the repository.
  it("reads no sources for an org admin's own token with no role on the repository, and says so", async () => {
    listed(source("handbook", "collection_wide"));
    asOrgAdmin();
    render(repository());
    await screen.findByText("carol");
    // The readers stay this caller's to change.
    expect(screen.getByRole("button", { name: "Add reader" })).not.toHaveAttribute("aria-disabled");
    expect(await screen.findByText(NOT_READ)).toBeInTheDocument();
    expect(screen.queryByText("Loading the repository's document sources")).toBeNull();
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
  });

  // Fails if the dialog says nothing of the imported documents while the role read is out,
  // or reads the sources before the role says whether it may: the readers are already this
  // caller's to change.
  it("shows the loading line while an org admin's role on a repository is unread, then says no source was read", async () => {
    listed(source("handbook", "collection_wide"));
    let answer: (rows: api.MineRows) => void = () => {};
    vi.mocked(api.listMine).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    asOrgAdmin();
    useStore.setState({ myNamespaces: null });
    render(repository());
    await screen.findByText("carol");
    expect(screen.getByRole("button", { name: "Add reader" })).not.toHaveAttribute("aria-disabled");
    expect(await screen.findByText("Loading the repository's document sources")).toBeInTheDocument();
    expect(screen.queryByText(NOT_READ)).toBeNull();
    // The sentence arrives in a status region that is already in the page, so it is
    // announced, as the loading line it takes the place of is.
    const regions = screen.getAllByRole("status");
    answer(Object.assign([], { token_roles_read: true }));
    expect(regions).toContain((await screen.findByText(NOT_READ)).closest('[role="status"]'));
    expect(screen.queryByText("Loading the repository's document sources")).toBeNull();
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
  });

  // Pins the other side: the same caller as a reader by grant reads the sources.
  it("reads the sources for an org admin's own token that is a reader of the repository by grant", async () => {
    listed(source("handbook", "collection_wide"));
    asOrgAdmin({
      namespace: "code-x",
      role: "viewer",
      status: "active",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: false,
      kind: "code",
    });
    render(repository());
    expect(await screen.findByText(WIDE)).toBeInTheDocument();
    expect(sources.listKnowledgeSources).toHaveBeenCalledWith({ org: ORG, namespace: "code-x" }, expect.anything());
  });

  // Fails if a failed list_mine leaves a reader by grant with no word of the imported
  // documents: the list read here names the caller's role, and the server admits the read.
  // While list_mine is out nothing is sent: the role it answers decides.
  it("reads the sources once list_mine failed, for an org admin's own token the dialog's list names a reader", async () => {
    listed(source("handbook", "collection_wide"));
    vi.mocked(api.listGrants).mockResolvedValue({ rows: [...ROWS, grant("olga", "viewer")] } as never);
    let fail: (e: Error) => void = () => {};
    vi.mocked(api.listMine).mockImplementationOnce(() => new Promise((_, reject) => (fail = reject)));
    asOrgAdmin();
    useStore.setState({ myNamespaces: null });
    render(repository());
    await screen.findByText("carol");
    expect(await screen.findByText("Loading the repository's document sources")).toBeInTheDocument();
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
    fail(new Error("down"));
    expect(await screen.findByText(WIDE)).toBeInTheDocument();
    expect(sources.listKnowledgeSources).toHaveBeenCalledWith({ org: ORG, namespace: "code-x" }, expect.anything());
    expect(screen.queryByText(NOT_READ)).toBeNull();
  });

  // Fails if an admin claim's reach alone opens the read where the gate answered that the
  // token holds no role: a restricted namespace the token names with no direct grant, whose
  // members it still changes.
  it("reads no sources where the gate answered that the token holds no role, and says so", async () => {
    listed(source("handbook", "collection_wide"));
    const sealed: api.MyNamespaceEntry = {
      namespace: "sealed",
      role: "jwt",
      status: "active",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: false,
    };
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "olga",
        org: ORG,
        roles: ["ORG_ADMIN"],
        namespaces: ["sealed"],
        reads_org: true,
      },
      myNamespaces: Object.assign([sealed], { token_roles_read: true }),
    });
    render(<MembersDialog open onOpenChange={() => {}} org={ORG} namespace="sealed" />);
    await screen.findByText("carol");
    expect(screen.getByRole("button", { name: "Add member" })).not.toHaveAttribute("aria-disabled");
    expect(await screen.findByText(NOT_READ)).toBeInTheDocument();
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
  });

  it("words a namespace's and a repository's note without the collections read", async () => {
    // Held open: the loading line is where the place's noun shows.
    let answer: (list: { enabled: boolean; sources: KnowledgeSource[] }) => void = () => {};
    vi.mocked(sources.listKnowledgeSources).mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    const handbook = { enabled: true, sources: [source("handbook", "collection_wide")] };
    const { unmount } = render(<MembersDialog open onOpenChange={() => {}} org={ORG} namespace="team" manage />);
    expect(await screen.findByText("Loading the namespace's document sources")).toBeInTheDocument();
    answer(handbook);
    await screen.findByText(WIDE);
    unmount();
    render(<MembersDialog open onOpenChange={() => {}} org={ORG} namespace="code-x" kind="code" manage />);
    expect(await screen.findByText("Loading the repository's document sources")).toBeInTheDocument();
    answer(handbook);
    await screen.findByText(WIDE);
    expect(api.listCollections).not.toHaveBeenCalled();
  });
});
