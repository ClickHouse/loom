import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import type { ErasureListRow, ErasureStatus, WhoAmI } from "../../api";
import { useStore } from "../../lib/state";
import { ADDED_UNLISTED, ErasuresPanel } from "./Erasures";

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    listErasures: vi.fn(async () => ({ rows: [] })),
    requestErasure: vi.fn(async () => ({
      erasure_id: "e2",
      status: "completed",
      steps: [],
      residue_count: 0,
      failure_reason: "",
    })),
    getErasureStatus: vi.fn(),
    listCollections: vi.fn(async () => ({ collections: [], next_cursor: null })),
    exportErasureScope: vi.fn(async () => exportOf()),
    followErasureExport: vi.fn(),
  };
});
vi.mock("../../api/speakerErasure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/speakerErasure")>();
  return { ...actual, speakerPreview: vi.fn(), requestSpeakerErasure: vi.fn() };
});
// The Words kept out panel has its own tests; here it is the heading Details goes to.
vi.mock("./SpeakerSuppressions", async () => {
  const { createElement } = await import("react");
  return {
    WORDS_KEPT_OUT_ID: "words-kept-out",
    SpeakerSuppressions: () =>
      createElement("h3", { id: "words-kept-out", tabIndex: -1 }, "Words kept out after erasures"),
  };
});
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
import { toast } from "../../components/Toast";
import { requestSpeakerErasure, speakerPreview } from "../../api/speakerErasure";
import { confirmAction } from "../../components/ConfirmDialog";
import { ApiError } from "../../lib/errors";
import { NO_NAMESPACE_PICKED } from "../../lib/namespaceRole";
import { invalidateSharedCollections } from "../../lib/collectionPlaces";

/** A first export page: `memory` holds `rows` and names `next` when given. */
function exportOf(rows: unknown[] = [], next: { op: string; arguments: Record<string, unknown> } | null = null) {
  const section = (held: unknown[] = []) => ({ rows: held, count: held.length, truncated: false, next: null });
  return {
    exported_at: "",
    as_of: "2026-11-02T10:00:00",
    counts: {},
    memory: { ...section(rows), truncated: next !== null, next },
    knowledge: section(),
    read_receipts: section(),
  };
}

/** The text of the one file the dashboard saved through a link. */
async function savedText(createUrl: { mock: { calls: unknown[][] } }): Promise<string> {
  const blob = createUrl.mock.calls[0][0] as Blob;
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blob);
  });
}

const ROW: ErasureListRow = {
  erasure_id: "e1",
  scope_type: "namespace",
  scope_value: "ns1",
  requester: "alice",
  status: "completed",
  requested_at: "2000-01-01 00:00:00",
  completed_at: "2000-01-01 00:00:05",
  failure_reason: "",
  steps_completed_count: 9,
  reversals_count: 0,
};

const USER_ROW: ErasureListRow = { ...ROW, scope_type: "user_id", scope_value: "dana" };
const UNREAD_HEADING = "Collections no one can read now, in this organization";

/** A user erasure's status with `left` over it: its sources-without-reader fields. */
function userStatus(left: Partial<ErasureStatus> = {}): ErasureStatus {
  return {
    found: true,
    erasure_id: "e1",
    scope_type: "user_id",
    scope_value: "dana",
    requester: "alice",
    status: "completed",
    current_step: 99,
    requested_at: "2000-01-01 00:00:00",
    completed_at: "2000-01-01 00:00:05",
    failure_reason: null,
    residue_count: 0,
    residue: {},
    verified_at: "2000-01-01 00:00:09",
    ...left,
  };
}

/** The details dialog of the one listed erasure, once its status is drawn. */
async function openDetails(row: ErasureListRow, status: ErasureStatus) {
  invalidateSharedCollections();
  vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [row] });
  vi.mocked(api.getErasureStatus).mockResolvedValueOnce(status);
  render(<ErasuresPanel />);
  fireEvent.click(await screen.findByRole("button", { name: /Details of the erasure of/ }));
  const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
  await within(dialog).findByText("Left behind");
  return dialog;
}

// What `erasure.list` answers a user erasure erases; the dialog shows it as served.
const USER_ERASURE = "A user erasure erases everything Loom files under the user's id.";
// The dialog's own words for what a user erasure erases while none is served, and what stays.
const USER_ERASES =
  "Removes every memory, document and agent conversation filed under this user id, in every namespace, table and external backend.";
const USER_STAYS =
  "The user id is the end user an agent or app named when it wrote the rows. What a person wrote with their own account is filed under another user id and stays: only an erasure of its namespace removes it. Their words and items in meetings, chats and other sources stay too: 'A person's words and items across sources' removes those.";

function signIn(roles: string[], grant: "admin" | "writer" = "writer", ownToken = true) {
  // An org admin's own token is one the server admits past its claim and grants, and holds
  // the org-wide view (`org_reach`); a third-party client's session holds neither.
  const reads_org = ownToken && roles.includes("org_admin");
  const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "dev", roles, reads_org, org_reach: reads_org };
  useStore.setState({
    identity: { org: "dev", namespace: "ns1", agent: "loom-ui" },
    whoami,
    myNamespaces: [{ namespace: "ns1", role: grant, status: "active" } as never],
    // The store outlives a case: the org's rows one case gives are not the next one's.
    orgNamespaces: [],
  });
}

/** The Erase data dialog of an org admin whose rows are `mine` and whose org's rows name `org`. */
async function orgAdminErase(
  mine: { namespace: string; status?: string }[] = [{ namespace: "ns1" }, { namespace: "ns2" }],
  org: string[] = ["ns3"],
) {
  signIn(["org_admin"]);
  useStore.setState({
    myNamespaces: mine.map((m) => ({ role: "writer", status: "active", ...m })) as never,
    orgNamespaces: org.map((namespace) => ({ namespace, role: "jwt", kind: "memory", added: true })) as never,
  });
  render(<ErasuresPanel />);
  await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
  return screen.findByRole("dialog", { name: "Erase data" });
}

/** That dialog on the Chosen namespaces choice, with the group of namespaces it lists. */
async function chosenNamespaces(...rows: Parameters<typeof orgAdminErase>) {
  return chosenIn(await orgAdminErase(...rows));
}

async function chosenIn(dialog: HTMLElement) {
  await userEvent.click(within(dialog).getByRole("radio", { name: "Chosen namespaces" }));
  const group = within(dialog).getByRole("group", { name: "Namespaces" });
  const box = (name: string) => within(group).getByRole("checkbox", { name });
  /** Asserts the group lists exactly the boxes of `names`, in that order. */
  const lists = (names: string[]) => expect(within(group).queryAllByRole("checkbox")).toEqual(names.map(box));
  return { dialog, group, box, lists, erase: within(dialog).getByRole("button", { name: "Erase" }) };
}

beforeEach(() => signIn(["writer"]));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe("ErasuresPanel", () => {
  it("shows a caller who is not admin Erase and Export unavailable, with what each needs", async () => {
    render(<ErasuresPanel />);
    expect(await screen.findByText("No erasures yet")).toBeInTheDocument();
    const erase = screen.getByRole("button", { name: "Erase data" });
    expect(erase).toHaveAttribute("aria-disabled", "true");
    expect(erase).toHaveAccessibleDescription("Needs admin on ns1. An admin of it can grant that.");
    const exp = screen.getByRole("button", { name: "Export data" });
    expect(exp).toHaveAttribute("aria-disabled", "true");
    expect(exp).toHaveAccessibleDescription("Exporting data needs a token with an admin claim.");
    await userEvent.click(erase);
    await userEvent.click(exp);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("closes an open Erase when the role falls below admin, and erases nothing", async () => {
    signIn(["writer"], "admin");
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    expect(await screen.findByRole("dialog", { name: "Erase data" })).toBeInTheDocument();
    act(() => signIn(["writer"], "writer"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(api.requestErasure).not.toHaveBeenCalled();
  });

  it("erases the current namespace for its admin, after a confirmation, and reloads the list", async () => {
    signIn(["writer"], "admin");
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    // A namespace admin is not an org admin: the namespace is the one scope to erase, and
    // the preview of a person's words the other choice.
    expect(
      within(dialog)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual(["This namespace", "A person's words and items across sources"]);
    expect(within(dialog).getByRole("radio", { name: "This namespace" })).toBeChecked();
    expect(within(dialog).queryByRole("checkbox")).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() =>
      expect(api.requestErasure).toHaveBeenCalledWith(
        "dev",
        { scope_type: "namespace", scope_value: "ns1" },
        "alice",
        expect.anything(),
      ),
    );
    await waitFor(() => expect(api.listErasures).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull();
  });

  it("tells an admin by grant whose token claims less than writer what erasing needs", async () => {
    // erasure.request is authorized for the org at WRITER before the handler reads the grant.
    signIn(["viewer"], "admin");
    render(<ErasuresPanel />);
    expect(await screen.findByText("No erasures yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Erase data" })).toHaveAccessibleDescription(
      "Erasing data needs a token with a writer claim or above.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Erase data" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.requestErasure).not.toHaveBeenCalled();
  });

  it("says the access is still loading before whoami is read, on Erase and Export", async () => {
    useStore.setState({ whoami: null });
    render(<ErasuresPanel />);
    expect(await screen.findByText("No erasures yet")).toBeInTheDocument();
    for (const name of ["Erase data", "Export data"])
      expect(screen.getByRole("button", { name })).toHaveAccessibleDescription("Your access is still loading.");
  });

  it("names both what a caller lacks when it is neither admin here nor holds a writer claim", async () => {
    signIn(["viewer"], "writer");
    render(<ErasuresPanel />);
    expect(await screen.findByText("No erasures yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Erase data" })).toHaveAccessibleDescription(
      "Erasing data needs admin on ns1 and a token with a writer claim or above.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Erase data" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.requestErasure).not.toHaveBeenCalled();
  });

  it("tells a token scoped per namespace that erasing needs a writer claim, the server's own refusal", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: [], namespaces: ["ns1"] },
      myNamespaces: [],
    });
    render(<ErasuresPanel />);
    expect(await screen.findByText("No erasures yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Erase data" })).toHaveAccessibleDescription(
      "Erasing data needs a token with a writer claim or above.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Erase data" }));
    expect(api.requestErasure).not.toHaveBeenCalled();
  });

  it("offers an admin by grant the erase of the namespace, and its export unavailable", async () => {
    // Export is authorized for the org, where only a claim reaches; erase reads the grant.
    signIn(["writer"], "admin");
    render(<ErasuresPanel />);
    expect(await screen.findByRole("button", { name: "Erase data" })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("button", { name: "Export data" })).toHaveAccessibleDescription(
      "Exporting data needs a token with an admin claim.",
    );
  });

  it("offers a delegated admin token the export of a namespace only where it acts as admin", async () => {
    // The gate caps a delegated token's admin claim at its creator's grant: writer on ns1.
    const delegated: WhoAmI = { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"], delegated: true };
    const mine = (token_role: "admin" | "writer") => [
      { namespace: "ns1", role: "admin", status: "active", token_role },
    ];
    useStore.setState({ whoami: delegated, myNamespaces: mine("writer") as never });
    render(<ErasuresPanel />);
    expect(await screen.findByText("No erasures yet")).toBeInTheDocument();
    const exp = screen.getByRole("button", { name: "Export data" });
    expect(exp).toHaveAttribute("aria-disabled", "true");
    expect(exp).toHaveAccessibleDescription(
      "Needs admin on ns1. This token acts as writer there: its own role, and any grant it acts within there, limit it.",
    );
    act(() => useStore.setState({ myNamespaces: mine("admin") as never }));
    expect(screen.getByRole("button", { name: "Export data" })).not.toHaveAttribute("aria-disabled");
  });

  it("offers a flat admin token the export of a namespace only where its grant there is admin", async () => {
    // The gate caps the claim at the grant the token's subject holds on ns1: writer.
    signIn(["admin"]);
    render(<ErasuresPanel />);
    expect(await screen.findByText("No erasures yet")).toBeInTheDocument();
    const exp = screen.getByRole("button", { name: "Export data" });
    expect(exp).toHaveAttribute("aria-disabled", "true");
    expect(exp).toHaveAccessibleDescription("Needs admin on ns1. An admin of it can grant that.");
    await userEvent.click(exp);
    expect(screen.queryByRole("dialog")).toBeNull();
    act(() => signIn(["admin"], "admin"));
    expect(screen.getByRole("button", { name: "Export data" })).not.toHaveAttribute("aria-disabled");
  });

  it("opens the page that previews a person's words in place of the table, and back", async () => {
    signIn(["writer"], "admin");
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("radio", { name: "A person's words and items across sources" }));
    expect(
      within(dialog).getByText(
        "Removes one person's words and items across sources, as its preview lists them, and the decisions and other derived records that quote them. It leaves what is filed under their user id: for a request that covers all of a Loom user's personal data, use 'One user id, across the org' too, once every erasure of the person's words has completed and the person has been answered.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Continue" }));
    expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull();
    const crumbs = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(crumbs).toHaveTextContent("Erasures › Erase a person's words");
    expect(screen.getByRole("heading", { name: "Erase a person's words" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Erase data" })).toBeNull();
    expect(api.requestErasure).not.toHaveBeenCalled();
    await userEvent.click(within(crumbs).getByRole("button", { name: "Erasures" }));
    expect(await screen.findByRole("button", { name: "Erase data" })).toBeInTheDocument();
  });

  it("offers no preview of a person's words to a caller who may not erase", async () => {
    signIn(["writer"], "writer");
    render(<ErasuresPanel />);
    expect(await screen.findByRole("button", { name: "Erase data" })).toHaveAttribute("aria-disabled", "true");
  });

  it("lets an org admin erase one user, and refuses a user id that names no one", async () => {
    signIn(["org_admin"]);
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("radio", { name: "One user id, across the org" }));
    const field = within(dialog).getByLabelText("User id");
    await userEvent.type(field, "-");
    expect(within(dialog).getByText("Name one user")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Erase" })).toBeDisabled();
    await userEvent.clear(field);
    await userEvent.type(field, "bob");
    // Every erasure deletes: no option asks for less.
    expect(within(dialog).queryByRole("checkbox")).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() =>
      expect(api.requestErasure).toHaveBeenCalledWith(
        "dev",
        { scope_type: "user_id", scope_value: "bob" },
        "alice",
        expect.anything(),
      ),
    );
  });

  it("offers an org admin's third-party session no user id across the org, as the server refuses it", async () => {
    // The session keeps org_admin, but not the org-wide view that erasing or exporting
    // across the org takes.
    signIn(["org_admin"], "admin", false);
    render(<ErasuresPanel />);
    for (const name of ["Erase data", "Export data"]) {
      await userEvent.click(await screen.findByRole("button", { name }));
      const dialog = await screen.findByRole("dialog", { name });
      expect(within(dialog).queryByRole("radio", { name: "One user id, across the org" })).toBeNull();
      expect(within(dialog).queryByRole("radio", { name: "Chosen namespaces" })).toBeNull();
      await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    }
  });

  // Fails when the choice is missing or out of its place, when the confirmation names
  // other namespaces than the request, or when the ticks go out as more than one request.
  it("offers an org admin chosen namespaces, names each in the confirmation and sends one list", async () => {
    const open = await orgAdminErase();
    expect(
      within(open)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual([
      "This namespace",
      "One user id, across the org",
      "Chosen namespaces",
      "A person's words and items across sources",
    ]);
    expect(within(open).getByRole("radio", { name: "This namespace" })).toBeChecked();
    const { dialog, group, box, lists, erase } = await chosenIn(open);
    expect(
      within(dialog).getByText(
        "Removes every memory, document, conversation and event Loom holds for each chosen namespace, as one erasure, then checks that none is left.",
      ),
    ).toBeInTheDocument();
    expect(group).toHaveAccessibleDescription("The namespaces the header's picker lists.");
    lists(["ns1", "ns2", "ns3"]);
    for (const name of ["ns1", "ns2", "ns3"]) expect(box(name)).not.toBeChecked();
    expect(erase).toBeDisabled();
    // The request names them in the group's order, not the order of the ticks.
    await userEvent.click(box("ns3"));
    await userEvent.click(box("ns1"));
    await userEvent.click(erase);
    await waitFor(() => expect(api.requestErasure).toHaveBeenCalledTimes(1));
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Erase everything for 2 namespaces?",
        message:
          "ns1, ns3: every row is deleted, in every table and external backend, as one erasure. Nothing can be restored.",
        confirmLabel: "Erase",
        danger: true,
      }),
    );
    expect(api.requestErasure).toHaveBeenCalledWith(
      "dev",
      { scope_type: "namespace_list", scope_value: '["ns1","ns3"]' },
      "alice",
      expect.anything(),
    );
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(toast).toHaveBeenCalledWith("Erasure completed", "ok");
    await waitFor(() => expect(api.listErasures).toHaveBeenCalledTimes(2));
  });

  // Fails when one ticked name goes out as the scope of a single namespace.
  it("sends one chosen namespace as a list of one", async () => {
    const { box, erase } = await chosenNamespaces();
    await userEvent.click(box("ns2"));
    await userEvent.click(erase);
    await waitFor(() => expect(api.requestErasure).toHaveBeenCalledTimes(1));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Erase everything for 1 namespace?",
        message:
          "ns2: every row is deleted, in every table and external backend, as one erasure. Nothing can be restored.",
      }),
    );
    expect(api.requestErasure).toHaveBeenCalledWith(
      "dev",
      { scope_type: "namespace_list", scope_value: '["ns2"]' },
      "alice",
      expect.anything(),
    );
  });

  // Fails when the group offers a collection or a namespace the caller only asked to join,
  // or leaves out a namespace the org's rows hold because the caller asked to join it.
  it("lists no collection and no pending request among the namespaces to choose", async () => {
    const { lists } = await chosenNamespaces(
      [
        { namespace: "ns1" },
        { namespace: "ns2", status: "pending" },
        { namespace: "ns3", status: "pending" },
        { namespace: "col-team" },
      ],
      ["ns3"],
    );
    lists(["ns1", "ns3"]);
  });

  it("sends nothing when the confirmation of chosen namespaces is cancelled", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const { dialog, box, erase } = await chosenNamespaces();
    await userEvent.click(box("ns1"));
    await userEvent.click(box("ns2"));
    await userEvent.click(erase);
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    await act(() => new Promise((r) => setTimeout(r, 0)));
    expect(api.requestErasure).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Erase data" })).toBe(dialog);
    expect(box("ns1")).toBeChecked();
    expect(box("ns2")).toBeChecked();
    expect(box("ns3")).not.toBeChecked();
  });

  it("keeps a refused erasure of chosen namespaces in its dialog, with its ticks", async () => {
    vi.mocked(api.requestErasure).mockRejectedValueOnce(
      new ApiError({ status: 404, message: "namespace not found", requestId: "r-5" }),
    );
    const { dialog, box, lists, erase } = await chosenNamespaces();
    await userEvent.click(box("ns1"));
    await userEvent.click(box("ns3"));
    await userEvent.click(erase);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      /^Couldn't erase 2 chosen namespaces: .*namespace not found/,
    );
    lists(["ns1", "ns2", "ns3"]);
    expect(box("ns1")).toBeChecked();
    expect(box("ns3")).toBeChecked();
    expect(box("ns2")).not.toBeChecked();
    expect(erase).toBeEnabled();
    expect(api.requestErasure).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a running request's group follows the lists of the moment, so a name that
  // was sent goes out of sight, or when a second request can start over the first.
  it("shows the names a running erasure of chosen namespaces sent, ticked and disabled", async () => {
    vi.mocked(api.requestErasure).mockImplementationOnce(() => new Promise(() => undefined));
    const { dialog, box, lists, erase } = await chosenNamespaces();
    await userEvent.click(box("ns1"));
    await userEvent.click(box("ns3"));
    await userEvent.click(erase);
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled());
    for (const radio of within(dialog).getAllByRole("radio")) expect(radio).toBeDisabled();
    lists(["ns1", "ns3"]);
    for (const name of ["ns1", "ns3"]) {
      expect(box(name)).toBeChecked();
      expect(box(name)).toBeDisabled();
    }
    expect(erase).toBeDisabled();
    // The org's rows no longer name ns3: the request that runs still does.
    act(() => useStore.setState({ orgNamespaces: [] }));
    lists(["ns1", "ns3"]);
    expect(box("ns3")).toBeChecked();
    await userEvent.click(erase);
    expect(api.requestErasure).toHaveBeenCalledTimes(1);
  });

  it("dismisses the confirmation of chosen namespaces when the claim goes and no scope is left, and sends nothing", async () => {
    let asked: AbortSignal | undefined;
    vi.mocked(confirmAction).mockImplementationOnce(
      (opts) =>
        new Promise((resolve) => {
          asked = opts.signal;
          opts.signal?.addEventListener("abort", () => resolve(false));
        }),
    );
    const { box, erase } = await chosenNamespaces();
    await userEvent.click(box("ns1"));
    await userEvent.click(erase);
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    // The token is a writer's now, by claim and by grant on ns1: no scope is left to it.
    act(() => signIn(["writer"]));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(asked?.aborted).toBe(true);
    await act(() => new Promise((r) => setTimeout(r, 0)));
    expect(api.requestErasure).not.toHaveBeenCalled();
  });

  it("with no namespace picked tells only a token that may erase to pick one", async () => {
    for (const [roles, reason] of [
      [["viewer"], "Erasing data needs a token with a writer claim or above."],
      [["writer"], NO_NAMESPACE_PICKED],
    ] as const) {
      signIn([...roles]);
      useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } });
      render(<ErasuresPanel />);
      expect(await screen.findByRole("button", { name: "Erase data" })).toHaveAccessibleDescription(reason);
      cleanup();
    }
  });

  it("with no namespace picked offers an org admin a user id and chosen namespaces, and erases that user", async () => {
    signIn(["org_admin"]);
    useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } });
    vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [], user_erasure_sentence: USER_ERASURE });
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    // The org-wide scopes are the ones to erase, one user chosen first; and what it erases
    // and leaves is said, the server's sentence first.
    expect(within(dialog).getByRole("radio", { name: "One user id, across the org" })).toBeChecked();
    expect(within(dialog).getByRole("radio", { name: "Chosen namespaces" })).toBeInTheDocument();
    expect(within(dialog).queryByRole("radio", { name: "This namespace" })).toBeNull();
    expect(within(dialog).getByText(`${USER_ERASURE} ${USER_STAYS}`)).toBeInTheDocument();
    await userEvent.type(within(dialog).getByLabelText("User id"), "bob");
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Erase everything filed under user id bob across the org?",
        message: `${USER_ERASURE} What people wrote under their own accounts stays. Nothing can be restored.`,
      }),
    );
    await waitFor(() =>
      expect(api.requestErasure).toHaveBeenCalledWith(
        "dev",
        { scope_type: "user_id", scope_value: "bob" },
        "alice",
        expect.anything(),
      ),
    );
  });

  // Fails when a user erasure's dialog or confirmation reads only what stays while no
  // sentence is served: before the list answers, after it fails, or from a server a
  // release behind.
  it("says what a user erasure erases in its own words while the list serves no sentence", async () => {
    signIn(["org_admin"]);
    useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } });
    vi.mocked(api.listErasures).mockReturnValueOnce(new Promise(() => undefined));
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    expect(within(dialog).getByText(`${USER_ERASES} ${USER_STAYS}`)).toBeInTheDocument();
    await userEvent.type(within(dialog).getByLabelText("User id"), "bob");
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: `${USER_ERASES} What people wrote under their own accounts stays. Nothing can be restored.`,
      }),
    );
  });

  it("shows an open Erase the scopes left when the namespace empties", async () => {
    signIn(["org_admin"]);
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    expect(within(await screen.findByRole("dialog", { name: "Erase data" })).getByRole("radiogroup")).toBeVisible();
    // A Back to the address with no namespace picked.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await waitFor(() => expect(within(dialog).queryByRole("radio", { name: "This namespace" })).toBeNull());
    expect(within(dialog).getByRole("radio", { name: "One user id, across the org" })).toBeChecked();
    expect(within(dialog).getByLabelText("User id")).toBeInTheDocument();
    expect(within(dialog).queryByText("Namespace")).toBeNull();
  });

  it("shows a running erasure's own scope when the namespace empties, and names it in the refusal", async () => {
    signIn(["org_admin"]);
    let refuse: (e: unknown) => void = () => undefined;
    vi.mocked(api.requestErasure).mockImplementationOnce(() => new Promise((_, reject) => (refuse = reject)));
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled());
    // A Back to the address with no namespace picked, while the namespace's erasure runs:
    // the same dialog, still busy, still showing the scope it sent.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } }));
    expect(screen.getByRole("dialog", { name: "Erase data" })).toBe(dialog);
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(within(dialog).getByText("This namespace")).toBeInTheDocument();
    expect(within(dialog).getByText("ns1")).toBeInTheDocument();
    expect(within(dialog).queryByLabelText("User id")).toBeNull();
    act(() => refuse(new ApiError({ status: 409, message: "erasure refused", requestId: "r-2" })));
    // Idle, it shows the scope still offered, and the refusal says which scope it was for.
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent(/^Couldn't erase namespace ns1: .*erasure refused/);
    expect(within(dialog).getByText("One user id, across the org")).toBeInTheDocument();
    expect(within(dialog).queryByText("ns1")).toBeNull();
    expect(api.requestErasure).toHaveBeenCalledTimes(1);
  });

  it("keeps a namespace admin's running erasure open when the gate closes, and shows its refusal", async () => {
    signIn(["writer"], "admin");
    let refuse: (e: unknown) => void = () => undefined;
    vi.mocked(api.requestErasure).mockImplementationOnce(() => new Promise((_, reject) => (refuse = reject)));
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled());
    // A Back to no namespace leaves this token no scope: Erase's gate now has a reason.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } }));
    // (Behind the open dialog, so hidden to the accessibility tree.)
    expect(screen.getByRole("button", { name: "Erase data", hidden: true })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("dialog", { name: "Erase data" })).toBe(dialog);
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(within(dialog).getByText("ns1")).toBeInTheDocument();
    act(() => refuse(new ApiError({ status: 409, message: "erasure refused", requestId: "r-3" })));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Couldn't erase namespace ns1: /);
    expect(api.requestErasure).toHaveBeenCalledTimes(1);
  });

  it("keeps a refusal that lands below the gate in its dialog, with Erase disabled", async () => {
    signIn(["org_admin"]);
    let refuse: (e: unknown) => void = () => undefined;
    vi.mocked(api.requestErasure).mockImplementationOnce(() => new Promise((_, reject) => (refuse = reject)));
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("radio", { name: "One user id, across the org" }));
    await userEvent.type(within(dialog).getByLabelText("User id"), "bob");
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled());
    // whoami drops org_admin while the request runs: no scope is left to erase.
    act(() => signIn(["writer"]));
    act(() => refuse(new ApiError({ status: 403, message: "not org admin", requestId: "r-4" })));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Couldn't erase user id bob across the org: /);
    const erase = within(dialog).getByRole("button", { name: "Erase" });
    expect(erase).toBeDisabled();
    await userEvent.click(erase);
    expect(api.requestErasure).toHaveBeenCalledTimes(1);
  });

  it("dismisses an open confirm when the gate closes its dialog, and erases nothing", async () => {
    signIn(["writer"], "admin");
    let asked: AbortSignal | undefined;
    vi.mocked(confirmAction).mockImplementationOnce(
      (opts) =>
        new Promise((resolve) => {
          asked = opts.signal;
          opts.signal?.addEventListener("abort", () => resolve(false));
        }),
    );
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    // A Back while the confirm is open: the gate closes the dialog, which dismisses it.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(asked?.aborted).toBe(true);
    await act(() => new Promise((r) => setTimeout(r, 0)));
    expect(api.requestErasure).not.toHaveBeenCalled();
  });

  it("holds a running erasure's scope and user, and starts no second one", async () => {
    signIn(["org_admin"]);
    vi.mocked(api.requestErasure).mockImplementationOnce(() => new Promise(() => undefined));
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("radio", { name: "One user id, across the org" }));
    await userEvent.type(within(dialog).getByLabelText("User id"), "bob");
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled());
    for (const radio of within(dialog).getAllByRole("radio")) expect(radio).toBeDisabled();
    expect(within(dialog).getByLabelText("User id")).toBeDisabled();
    expect(within(dialog).getByLabelText("User id")).toHaveValue("bob");
    const erase = within(dialog).getByRole("button", { name: "Erase" });
    expect(erase).toBeDisabled();
    await userEvent.click(erase);
    expect(api.requestErasure).toHaveBeenCalledTimes(1);
  });

  it("exports the scope page by page into one JSON file", async () => {
    signIn(["admin"], "admin");
    const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:x");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const next = { op: "erasure.export", arguments: { cursor: "c2" } };
    vi.mocked(api.exportErasureScope).mockResolvedValueOnce(exportOf([{ k: 1 }], next));
    vi.mocked(api.followErasureExport).mockResolvedValueOnce({
      exported_at: "",
      as_of: "",
      counts: {},
      memory: { rows: [{ k: 2 }], count: 1, truncated: false, next: null },
    });
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Export data" }));
    const dialog = await screen.findByRole("dialog", { name: "Export data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Download" }));
    await waitFor(() => expect(createUrl).toHaveBeenCalledTimes(1));
    expect(api.exportErasureScope).toHaveBeenCalledWith(
      "dev",
      { scope_type: "namespace", scope_value: "ns1" },
      "alice",
      expect.anything(),
    );
    expect(api.followErasureExport).toHaveBeenCalledWith("dev", next, expect.anything());
    const held = JSON.parse(await savedText(createUrl));
    expect(held.memory).toEqual([{ k: 1 }, { k: 2 }]);
    expect(held.counts).toEqual({ memory: 2, knowledge: 0, read_receipts: 0 });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Export data" })).not.toBeInTheDocument());
  });

  it("offers Resume after a refused page and finishes the same file", async () => {
    signIn(["admin"], "admin");
    const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:x");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const next = { op: "erasure.export", arguments: { cursor: "c2" } };
    vi.mocked(api.exportErasureScope).mockResolvedValueOnce(exportOf([{ k: 1 }], next));
    vi.mocked(api.followErasureExport)
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", message: "busy", requestId: "r-9" }))
      .mockResolvedValueOnce({
        exported_at: "",
        as_of: "",
        counts: {},
        memory: { rows: [{ k: 2 }], count: 1, truncated: false },
      });
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Export data" }));
    const dialog = await screen.findByRole("dialog", { name: "Export data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Download" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      /Couldn't export namespace ns1 after 1 page.*r-9/,
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(createUrl).toHaveBeenCalledTimes(1));
    expect(JSON.parse(await savedText(createUrl)).memory).toEqual([{ k: 1 }, { k: 2 }]);
    expect(api.exportErasureScope).toHaveBeenCalledTimes(1);
  });

  it("exports one user's data for an org admin", async () => {
    signIn(["org_admin"]);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:x");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Export data" }));
    const dialog = await screen.findByRole("dialog", { name: "Export data" });
    // An export covers one namespace or one user id: it offers no list of namespaces.
    expect(
      within(dialog)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual(["This namespace", "One user id, across the org"]);
    await userEvent.click(within(dialog).getByRole("radio", { name: "One user id, across the org" }));
    await userEvent.type(within(dialog).getByLabelText("User id"), "bob");
    await userEvent.click(within(dialog).getByRole("button", { name: "Download" }));
    await waitFor(() =>
      expect(api.exportErasureScope).toHaveBeenCalledWith(
        "dev",
        { scope_type: "user_id", scope_value: "bob" },
        "alice",
        expect.anything(),
      ),
    );
    expect(toast).not.toHaveBeenCalled();
  });

  it("holds the dialog open while the erasure runs", async () => {
    signIn(["writer"], "admin");
    let finish: (v: Awaited<ReturnType<typeof api.requestErasure>>) => void = () => {};
    vi.mocked(api.requestErasure).mockImplementationOnce(() => new Promise((resolve) => (finish = resolve)));
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled());
    await userEvent.keyboard("{Escape}");
    expect(screen.getByRole("dialog", { name: "Erase data" })).toBeInTheDocument();
    finish({ erasure_id: "e2", status: "completed", steps: [], residue_count: 0, failure_reason: "" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
  });

  it.each([
    ["a network failure", new TypeError("Failed to fetch")],
    ["a Loom 5xx", new ApiError({ status: 500, code: "INTERNAL", message: "boom" })],
  ])("closes the erase dialog after %s, the saga perhaps registered", async (_name, err) => {
    signIn(["writer"], "admin");
    vi.mocked(api.requestErasure).mockRejectedValueOnce(err);
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(toast).toHaveBeenCalledWith(
      "The erasure may still be running; it shows below as in progress until it ends",
      "info",
    );
  });

  it.each([
    ["completed", "", "Erasure completed", "ok"],
    ["failed", "memory.tombstone: TIMEOUT", "Erasure failed: memory.tombstone: TIMEOUT", "error"],
    // The request's run stepped aside for another run of the saga that is still working.
    ["in_progress", "", "The erasure may still be running; it shows below as in progress until it ends", "info"],
  ] as const)("toasts an erasure answered %s", async (status, reason, text, kind) => {
    signIn(["writer"], "admin");
    vi.mocked(api.requestErasure).mockResolvedValueOnce({
      erasure_id: "e2",
      status,
      steps: [],
      residue_count: 0,
      failure_reason: reason,
    });
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(toast).toHaveBeenCalledWith(text, kind);
  });

  it("toasts the memories a user erasure did not reach: those the person wrote under their own account", async () => {
    signIn(["org_admin"]);
    vi.mocked(api.requestErasure).mockResolvedValueOnce({
      erasure_id: "e2",
      status: "completed",
      steps: [],
      residue_count: 0,
      failure_reason: "",
      memories_written_left: [
        { namespace: "team-x", memories: 2 },
        { namespace: "team-y", memories: 1 },
      ],
      memories_written_left_truncated: true,
    });
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("radio", { name: "One user id, across the org" }));
    await userEvent.type(within(dialog).getByLabelText("User id"), "bob");
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(toast).toHaveBeenCalledWith(
      "Erasure completed. Not erased: 3 memories bob wrote under their own account, filed under another user id, usually '-' (team-x 2, team-y 1, and more namespaces); a namespace erasure removes them.",
      "info",
    );
  });

  it("toasts that a user erasure could not count what the person wrote under their own account", async () => {
    signIn(["org_admin"]);
    vi.mocked(api.requestErasure).mockResolvedValueOnce({
      erasure_id: "e2",
      status: "completed",
      steps: [],
      residue_count: 0,
      failure_reason: "",
      memories_written_left: null,
    });
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    const dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("radio", { name: "One user id, across the org" }));
    await userEvent.type(within(dialog).getByLabelText("User id"), "bob");
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(toast).toHaveBeenCalledWith(
      "Erasure completed. Couldn't count the memories this person wrote under their own account: open its details in a moment.",
      "info",
    );
  });

  it("keeps a refused erase in its dialog, and closes on no answer, the saga perhaps still running", async () => {
    signIn(["writer"], "admin");
    vi.mocked(api.requestErasure).mockRejectedValueOnce(new ApiError({ status: 403, message: "not admin" }));
    render(<ErasuresPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
    let dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Erase" })).toBeEnabled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

    vi.mocked(api.requestErasure).mockRejectedValueOnce(new ApiError({ status: 504, message: "Gateway Timeout" }));
    await userEvent.click(screen.getByRole("button", { name: "Erase data" }));
    dialog = await screen.findByRole("dialog", { name: "Erase data" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Erase" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull());
    expect(toast).toHaveBeenCalledWith(
      "The erasure may still be running; it shows below as in progress until it ends",
      "info",
    );
  });

  it("says a running saga was not checked yet", async () => {
    vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [ROW] });
    vi.mocked(api.getErasureStatus).mockResolvedValueOnce({
      found: true,
      erasure_id: "e1",
      scope_type: "namespace",
      scope_value: "ns1",
      requester: "alice",
      status: "in_progress",
      current_step: 2,
      requested_at: "2000-01-01 00:00:00",
      completed_at: null,
      failure_reason: null,
      residue_count: 0,
      residue: {},
      verified_at: null,
    });
    render(<ErasuresPanel />);
    fireEvent.click(await screen.findByRole("button", { name: /Details of the erasure of namespace ns1 requested/ }));
    const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
    expect(await within(dialog).findByText("Not checked yet")).toBeInTheDocument();
  });

  it("shows a saga's status and what it left behind", async () => {
    vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [ROW] });
    vi.mocked(api.getErasureStatus).mockResolvedValueOnce({
      found: true,
      erasure_id: "e1",
      scope_type: "namespace",
      scope_value: "ns1",
      requester: "alice",
      status: "failed",
      current_step: 3,
      requested_at: "2000-01-01 00:00:00",
      completed_at: null,
      failure_reason: "residue in loom.memory",
      residue_count: 2,
      residue: { "loom.memory": 2, "loom.chunks": 0 },
      verified_at: "2000-01-01 00:00:09",
    });
    render(<ErasuresPanel />);
    fireEvent.click(await screen.findByRole("button", { name: /Details of the erasure of namespace ns1/ }));
    const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
    expect(await within(dialog).findByText("residue in loom.memory")).toBeInTheDocument();
    expect(within(dialog).getByText("loom.memory: 2")).toBeInTheDocument();
    expect(within(dialog).queryByText(/loom.chunks/)).toBeNull();
    expect(api.getErasureStatus).toHaveBeenCalledWith("e1", expect.anything());
  });

  // Fails when the stores an erasure reached show their census keys rather than their
  // labels, or when the noncurrent-version reason is cut.
  it("names what an erasure left and every store it reached by label", async () => {
    const reason =
      "Erased originals stay as earlier versions in the document bucket, which has no noncurrent-version expiry.";
    vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [ROW] });
    vi.mocked(api.getErasureStatus).mockResolvedValueOnce({
      found: true,
      erasure_id: "e1",
      scope_type: "namespace",
      scope_value: "ns1",
      requester: "alice",
      status: "failed",
      current_step: 3,
      requested_at: "2000-01-01 00:00:00",
      completed_at: "2000-01-01 00:00:09",
      failure_reason: reason,
      residue_count: 1,
      residue: { "objects.noncurrent_versions": 1 },
      verified_at: "2000-01-01 00:00:09",
      copies_reached: [
        { store: "loom.knowledge_chunks", label: "Knowledge chunks", residue: 0, step: "documents.tombstone" },
        {
          store: "objects.noncurrent_versions",
          label: "Earlier versions of document files",
          residue: 1,
          note: "no_noncurrent_expiry",
        },
        {
          store: "process_caches",
          label: "Server caches",
          residue: 0,
          gone_by: "2000-01-01T00:05:09.000Z",
          note: "ttl",
        },
      ],
    });
    render(<ErasuresPanel />);
    fireEvent.click(await screen.findByRole("button", { name: /Details of the erasure of namespace ns1/ }));
    const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
    expect(await within(dialog).findByText(reason)).toBeInTheDocument();
    expect(within(dialog).getByText("Earlier versions of document files: 1")).toBeInTheDocument();
    expect(
      within(dialog).getByText("Earlier versions of document files: 1 · no noncurrent expiry"),
    ).toBeInTheDocument();
    expect(within(dialog).getByText(/^Server caches: 0 · gone by .* · expire by time$/)).toBeInTheDocument();
    expect(within(dialog).getByText("1 more store with nothing left")).toBeInTheDocument();
    expect(within(dialog).getByText("Knowledge chunks: 0", { exact: true })).toBeInTheDocument();
    expect(within(dialog).queryByText(/objects\.noncurrent_versions|loom\.knowledge_chunks/)).toBeNull();
  });

  // Fails when the details leave out a source owner the erasure told, its channel, how far
  // the notice got and why it failed, show a count a mirror receipt withholds, or leave
  // out the sources past the notices one erasure sends.
  it("lists each source owner the erasure told, and how far the notice got", async () => {
    vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [ROW] });
    vi.mocked(api.getErasureStatus).mockResolvedValueOnce({
      found: true,
      erasure_id: "e1",
      scope_type: "namespace",
      scope_value: "ns1",
      requester: "alice",
      status: "completed",
      current_step: 3,
      requested_at: "2000-01-01 00:00:00",
      completed_at: "2000-01-01 00:00:09",
      failure_reason: null,
      residue_count: 0,
      residue: {},
      verified_at: "2000-01-01 00:00:09",
      owner_notices: [
        {
          source: "pages",
          namespace: "ns1",
          channel: "webhook",
          state: "delivered",
          reason: "",
          documents: 12,
          raw_copy: "owner_managed",
        },
        {
          source: "pushed",
          namespace: "ns1",
          channel: "none",
          state: "failed",
          reason: "no_channel",
          documents: null,
          raw_copy: "owner_managed",
        },
      ],
      owner_notices_cut: 3,
    });
    render(<ErasuresPanel />);
    fireEvent.click(await screen.findByRole("button", { name: /Details of the erasure of namespace ns1/ }));
    const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
    expect(await within(dialog).findByText("Source owners told")).toBeInTheDocument();
    expect(
      within(dialog).getByText("3 more sources past the notices one erasure sends: owners not told"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("ns1/pages · 12 copies · owner webhook · delivered · raw records kept by the owner"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "ns1/pushed · no channel · failed (no owner webhook or verified email) · raw records kept by the owner",
      ),
    ).toBeInTheDocument();
  });

  // Fails when a scope shows its raw ledger value (`namespace_list={"namespaces": …}`,
  // `user_id=dana`), when a long list fills the row, or when the list's external flag is
  // not said in words; the details dialog names every namespace.
  it("names each erasure's scope in words", async () => {
    const list = (names: string[], external?: boolean) =>
      JSON.stringify(external === undefined ? names : { namespaces: names, external });
    vi.mocked(api.listErasures).mockResolvedValueOnce({
      rows: [
        { ...ROW, erasure_id: "a", scope_type: "namespace_list", scope_value: list(["team-y", "quinn-team"], true) },
        { ...ROW, erasure_id: "b", scope_type: "namespace_list", scope_value: list(["a1", "a2", "a3", "a4", "a5"]) },
        { ...ROW, erasure_id: "c", scope_type: "namespace_list", scope_value: list(["solo"], false) },
        { ...USER_ROW, erasure_id: "d" },
        { ...ROW, erasure_id: "e" },
        {
          ...ROW,
          erasure_id: "f",
          scope_type: "session",
          scope_value: JSON.stringify({ namespace: "ns1", session_id: "s-9" }),
        },
      ],
    });
    render(<ErasuresPanel />);
    const table = await screen.findByRole("table", { name: "Erasures" });
    await within(table).findByText("2 namespaces: team-y, quinn-team");
    expect(within(table).getByText("5 namespaces: a1, a2, a3 and 2 more")).toBeInTheDocument();
    expect(within(table).getByText("1 namespace: solo")).toBeInTheDocument();
    expect(within(table).getAllByText("External systems erased too")).toHaveLength(2);
    expect(within(table).getByText("External systems left out")).toBeInTheDocument();
    expect(within(table).getByText("User id dana")).toBeInTheDocument();
    expect(within(table).getByText("Namespace ns1")).toBeInTheDocument();
    expect(within(table).getByText("Session s-9 in ns1")).toBeInTheDocument();
    expect(within(table).queryByText(/[{=]/)).toBeNull();
    expect(screen.getByRole("button", { name: /Details of the erasure of 5 namespaces: a1, a2, a3 and 2 more/ }));

    vi.mocked(api.getErasureStatus).mockResolvedValueOnce({
      ...userStatus(),
      scope_type: "namespace_list",
      scope_value: list(["a1", "a2", "a3", "a4", "a5"]),
    });
    fireEvent.click(screen.getByRole("button", { name: /Details of the erasure of 5 namespaces/ }));
    const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
    expect(await within(dialog).findByText("5 namespaces: a1, a2, a3, a4, a5")).toBeInTheDocument();
  });

  it.each(["failed", "completed"] as const)(
    "shows unavailable counts for a terminal %s receipt without evidence",
    async (status) => {
      vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [ROW] });
      vi.mocked(api.getErasureStatus).mockResolvedValueOnce({
        found: true,
        erasure_id: "e1",
        scope_type: "namespace",
        scope_value: "ns1",
        requester: "alice",
        status,
        current_step: 3,
        requested_at: "2000-01-01 00:00:00",
        completed_at: "2000-01-01 00:00:09",
        failure_reason: status === "failed" ? "ERASURE_FAILED" : null,
        residue_count: 0,
        residue: {},
        verified_at: null,
      });
      render(<ErasuresPanel />);
      fireEvent.click(await screen.findByRole("button", { name: /Details of the erasure of namespace ns1/ }));
      const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
      expect(await within(dialog).findByText("Counts unavailable")).toBeInTheDocument();
      expect(within(dialog).queryByText("Nothing")).toBeNull();
      expect(within(dialog).queryByText("Verified")).toBeNull();
      expect(within(dialog).queryByText("Not checked yet")).toBeNull();
    },
  );

  // Fails when a failed erasure whose counts are withheld reads as having left nothing: an
  // empty residue beside a census time then says nothing of what it left.
  it.each([
    ["session", '{"namespace": "ns1", "session_id": "s1"}', "failed", "Counts withheld"],
    ["session", '{"namespace": "ns1", "session_id": "s1"}', "completed", "Nothing"],
    ["namespace", "ns1", "failed", "Counts withheld"],
    ["namespace", "ns1", "completed", "Nothing"],
  ] as const)(
    "says what a %s erasure of %s that %s left behind without its counts",
    async (scopeType, scopeValue, status, left) => {
      const row = { ...ROW, scope_type: scopeType, scope_value: scopeValue };
      const dialog = await openDetails(row, {
        found: true,
        erasure_id: "e1",
        scope_type: scopeType,
        scope_value: scopeValue,
        requester: "alice",
        status,
        current_step: status === "failed" ? 14 : 99,
        requested_at: "2000-01-01 00:00:00",
        completed_at: "2000-01-01 00:00:09",
        failure_reason: status === "failed" ? "verify.residue: ErasureResidueError" : null,
        residue_count: 0,
        residue: {},
        verified_at: "2000-01-01 00:00:09",
        counts_withheld: true,
        copies_reached: null,
      });
      expect(within(dialog).getByText(left)).toBeInTheDocument();
      if (status === "failed") expect(within(dialog).queryByText("Nothing")).toBeNull();
    },
  );

  it("names each source under the present-state heading", async () => {
    const dialog = await openDetails(
      USER_ROW,
      userStatus({
        sources_without_reader: [
          { namespace: "col-plans", name: "design-decks", kind: "gdrive" },
          { namespace: "col-plans", name: "tickets", kind: "mcp" },
        ],
        sources_without_reader_truncated: true,
      }),
    );
    const section = within(dialog).getByRole("region", { name: UNREAD_HEADING });
    const lines = within(section)
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(lines).toEqual(["col-plans: design-decks (Google Drive)", "col-plans: tickets (worker source)"]);
    expect(within(section).getByText("More sources than are listed here.")).toBeInTheDocument();
    expect(
      within(section).getByText(
        "Nothing was retired: each source keeps syncing. Erase the collection, or grant it a reader as an org admin.",
      ),
    ).toBeInTheDocument();
  });

  it("links a collection only for a viewer who reaches it", async () => {
    vi.mocked(api.listCollections).mockResolvedValueOnce({
      collections: [{ namespace: "col-plans", parent: "", personal: false, role: "viewer", title: "Plans" }],
      next_cursor: null,
    });
    const navigate = vi.fn();
    const real = useStore.getState().navigate;
    useStore.setState({ navigate });
    try {
      const dialog = await openDetails(
        USER_ROW,
        userStatus({
          sources_without_reader: [
            { namespace: "col-plans", name: "design-decks", kind: "gdrive" },
            { namespace: "col-hidden", name: "wiki", kind: "notion" },
          ],
        }),
      );
      const section = within(dialog).getByRole("region", { name: UNREAD_HEADING });
      await userEvent.click(await within(section).findByRole("button", { name: "Plans" }));
      expect(navigate).toHaveBeenCalledWith("knowledge", { query: { collection: "col-plans" } });
      // The other is a name the viewer cannot open: text, never a link.
      expect(within(section).getByText(/col-hidden/)).toBeInTheDocument();
      expect(within(section).getAllByRole("button")).toHaveLength(1);
      expect(within(section).queryByText("More sources than are listed here.")).toBeNull();
    } finally {
      useStore.setState({ navigate: real });
    }
  });

  it("says the list could not be read", async () => {
    const dialog = await openDetails(USER_ROW, userStatus({ sources_without_reader: null }));
    const section = within(dialog).getByRole("region", { name: UNREAD_HEADING });
    expect(within(section).getByText("Could not be read. Open the details again in a moment.")).toBeInTheDocument();
    expect(within(section).queryByText(/Nothing was retired/)).toBeNull();
    expect(api.listCollections).not.toHaveBeenCalled();
  });

  it("says the rest were not examined when no examined source is without a reader", async () => {
    // More sources than one read examines: an empty list is not "none" for the whole org.
    const dialog = await openDetails(
      USER_ROW,
      userStatus({ sources_without_reader: [], sources_without_reader_truncated: true }),
    );
    const section = within(dialog).getByRole("region", { name: UNREAD_HEADING });
    expect(
      within(section).getByText("None of the first 1,000 sources is in such a collection. The rest were not examined."),
    ).toBeInTheDocument();
    expect(within(section).queryByText(/Nothing was retired/)).toBeNull();
    expect(api.listCollections).not.toHaveBeenCalled();
  });

  it.each([
    ["an empty list", USER_ROW, userStatus({ sources_without_reader: [], sources_without_reader_truncated: false })],
    ["an older server", USER_ROW, userStatus()],
    [
      "another scope",
      ROW,
      userStatus({
        scope_type: "namespace",
        scope_value: "ns1",
        sources_without_reader: [{ namespace: "col-plans", name: "design-decks", kind: "gdrive" }],
      }),
    ],
  ])("shows no section for %s", async (_case, row, status) => {
    const dialog = await openDetails(row, status);
    expect(within(dialog).queryByText(UNREAD_HEADING)).toBeNull();
    expect(within(dialog).queryByText(/Nothing was retired/)).toBeNull();
    expect(api.listCollections).not.toHaveBeenCalled();
  });

  it.each([
    [
      "counts the memories the person wrote under their own account",
      [{ namespace: "team-x", memories: 1 }],
      "1 memory dana wrote under their own account, filed under another user id, usually '-' (team-x 1); a namespace erasure removes them",
    ],
    [
      "says the count could not be read",
      null,
      "Couldn't count the memories this person wrote under their own account. Open the details again in a moment.",
    ],
  ])("in a user erasure's Not erased row %s", async (_case, left, text) => {
    const dialog = await openDetails(USER_ROW, userStatus({ memories_written_left: left }));
    expect(within(dialog).getByText("Not erased")).toBeInTheDocument();
    expect(within(dialog).getByText(text)).toBeInTheDocument();
    // What is left behind speaks of the scope only, never "Nothing" beside what stays.
    expect(within(dialog).getByText("Nothing filed under this user id")).toBeInTheDocument();
    expect(within(dialog).queryByText("Nothing")).toBeNull();
  });

  it.each([
    ["none left", USER_ROW, userStatus({ memories_written_left: [] })],
    ["an answer without the count", USER_ROW, userStatus()],
    ["another scope", ROW, userStatus({ scope_type: "namespace", scope_value: "ns1", memories_written_left: null })],
  ])("shows no Not erased row for %s", async (_case, row, status) => {
    const dialog = await openDetails(row, status);
    expect(within(dialog).queryByText("Not erased")).toBeNull();
  });

  it("badges an erasure a legal hold keeps documents of, and links the hold from what it left", async () => {
    const waiting = [{ hold_id: "H-7", namespace: "ns1", documents: 1, turns: 0 }];
    const navigate = vi.fn();
    useStore.setState({ navigate } as never);
    const dialog = await openDetails(
      { ...ROW, held_skipped: 1, waiting_on_holds: waiting },
      userStatus({ scope_type: "namespace", scope_value: "ns1", held_skipped: 1, waiting_on_holds: waiting }),
    );
    expect(screen.getAllByText("1 on legal hold").length).toBeGreaterThanOrEqual(2);
    expect(within(dialog).getByText(/Nothing outside legal holds/)).toBeInTheDocument();
    expect(within(dialog).getByText(/1 document waits on/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Open legal hold H-7 in ns1" }));
    expect(navigate).toHaveBeenCalledWith("admin:legal_holds", { query: { hold: "H-7", hold_ns: "ns1" } });
  });

  // Fails when a receipt whose counts are withheld drops its stores reached, shows one as
  // "not counted" or a hold's wait as 0 documents: the counts are withheld, not zero.
  it("names the stores and holds of a receipt whose counts are withheld, without a count", async () => {
    const waiting = [{ hold_id: "H-7", namespace: "ns1", documents: 0, turns: 0 }];
    const dialog = await openDetails(
      { ...ROW, counts_withheld: true, waiting_on_holds: waiting },
      userStatus({
        scope_type: "namespace",
        scope_value: "ns1",
        counts_withheld: true,
        waiting_on_holds: waiting,
        copies_reached: [
          { store: "loom.knowledge_chunks", label: "Knowledge chunks", residue: null, rows: null, step: "x" },
          { store: "loom.memory", label: "Memory", residue: null, rows: null, step: "y" },
          {
            store: "process_caches",
            label: "Server caches",
            residue: null,
            gone_by: "2000-01-01T00:05:09.000Z",
            note: "ttl",
          },
        ],
      }),
    );
    expect(within(dialog).getByText(/^Server caches: withheld · gone by .* · expire by time$/)).toBeInTheDocument();
    expect(within(dialog).getByText("2 more stores, counts withheld")).toBeInTheDocument();
    expect(within(dialog).queryByText(/not counted/)).toBeNull();
    expect(within(dialog).getByText(/documents wait on/)).toBeInTheDocument();
    expect(screen.getAllByText("On legal hold").length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText(/0 documents|0 on legal hold|finishing/)).toBeNull();
  });

  // Fails when a receipt that tells an org admin its scope counts beside withheld ones
  // (`counts_withheld` with `held_skipped` set) shows a hold's wait or a told store without
  // its count, or a list row that tells its counts as withheld.
  it("counts the holds and stores a receipt tells beside withheld counts", async () => {
    const waiting = [{ hold_id: "H-7", namespace: "ns1", documents: 2, turns: 0 }];
    const dialog = await openDetails(
      { ...ROW, counts_withheld: false, held_skipped: 3, waiting_on_holds: waiting },
      userStatus({
        scope_type: "namespace",
        scope_value: "ns1",
        counts_withheld: true,
        held_skipped: 3,
        waiting_on_holds: waiting,
        copies_reached: [
          { store: "loom.memory", label: "Memory", residue: 0, rows: 5, step: "memory.tombstone" },
          { store: "loom.idempotency", label: "Replays", residue: null, rows: null, step: "idempotency.delete" },
        ],
      }),
    );
    expect(screen.getAllByText("2 on legal hold").length).toBeGreaterThanOrEqual(2);
    expect(within(dialog).getByText(/2 documents wait on/)).toBeInTheDocument();
    expect(within(dialog).getByText("Memory: 0")).toBeInTheDocument();
    expect(within(dialog).getByText("1 more store, counts withheld")).toBeInTheDocument();
    expect(screen.queryByText("On legal hold")).toBeNull();
  });

  it("says what it counts when the scope reaches namespaces whose holds the caller can't read", async () => {
    invalidateSharedCollections();
    vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [USER_ROW] });
    vi.mocked(api.getErasureStatus).mockResolvedValueOnce(userStatus({ holds_partial: true }));
    render(<ErasuresPanel />);
    fireEvent.click(await screen.findByRole("button", { name: /Details of the erasure of/ }));
    const dialog = await screen.findByRole("dialog", { name: "Erasure details" });
    expect(await within(dialog).findByText("Left behind, in namespaces you can read")).toBeInTheDocument();
    expect(within(dialog).getByText("Nothing filed under this user id")).toBeInTheDocument();
    expect(screen.queryByText(/on legal hold/)).toBeNull();
  });

  describe("speaker erasures", () => {
    const scope = JSON.stringify({
      namespaces: ["ns1"],
      identifiers: { emails: 2, slack_user_ids: 0, speaker_names: 1 },
    });
    const SPEAKER_ROW: ErasureListRow = {
      ...ROW,
      scope_type: "speaker",
      scope_value: scope,
      requester: "person:abc",
      reference: "PRIV-4411",
      documents_rewritten: 22,
      turns_removed: 312,
      decisions_purged: 9,
    };

    it("lists a speaker erasure by its identifiers, reference and counts, and its requester hashed", async () => {
      vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [SPEAKER_ROW] });
      render(<ErasuresPanel />);
      expect(await screen.findByText("Speaker · a person (2 emails, 1 name)")).toBeInTheDocument();
      expect(screen.getByText("22 documents, 312 turns, 9 decisions")).toBeInTheDocument();
      expect(screen.getByText("PRIV-4411")).toBeInTheDocument();
      expect(screen.getAllByText("the person (hashed)").length).toBeGreaterThan(0);
      expect(screen.queryByText(/person:abc/)).toBeNull();
    });

    it("counts the derived records a speaker erasure erased beside its other counts", async () => {
      const row = { ...SPEAKER_ROW, derived_erased: { document: 1, memory: 2, shadow: 0 } };
      vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [row] });
      render(<ErasuresPanel />);
      expect(await screen.findByText("22 documents, 312 turns, 9 decisions, 3 derived records")).toBeInTheDocument();
    });

    it("counts the kept decisions a speaker erasure removed the person from", async () => {
      const row = { ...SPEAKER_ROW, decisions_person_removed: 2 };
      vi.mocked(api.listErasures).mockResolvedValueOnce({ rows: [row] });
      render(<ErasuresPanel />);
      expect(
        await screen.findByText("22 documents, 312 turns, 9 decisions, 2 decisions kept with this person removed"),
      ).toBeInTheDocument();
    });

    it("finds the speaker erasures of one email for an admin", async () => {
      signIn(["writer"], "admin");
      render(<ErasuresPanel />);
      const field = await screen.findByRole("textbox", { name: "Find by email" });
      expect(field).toHaveAccessibleDescription("Loom matches the email's hash; it does not store the email.");
      await userEvent.type(field, "ana@acme.com");
      await userEvent.click(screen.getByRole("button", { name: "Find" }));
      await waitFor(() =>
        expect(api.listErasures).toHaveBeenLastCalledWith(
          { org: "dev" },
          expect.objectContaining({ personEmail: "ana@acme.com" }),
        ),
      );
      expect(await screen.findByText("No speaker erasure of this email")).toBeInTheDocument();
    });

    it("shows no rows for an email a replica a release behind could not filter by", async () => {
      signIn(["writer"], "admin");
      render(<ErasuresPanel />);
      await screen.findByText("No erasures yet");
      vi.mocked(api.listErasures).mockRejectedValueOnce(new Error(api.BY_EMAIL_NOT_READY));
      await userEvent.type(screen.getByRole("textbox", { name: "Find by email" }), "ana@acme.com");
      await userEvent.click(screen.getByRole("button", { name: "Find" }));
      expect(
        await screen.findByText(/Not every Loom replica can find erasures by email yet; retry in a minute/),
      ).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Details of the erasure of/ })).toBeNull();
    });

    it("details a speaker erasure's counts", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        requester: "human:dana@acme.com",
        reference: "PRIV-4411",
        documents_rewritten: 22,
        turns_removed: 312,
        titles_rewritten: 3,
        titles_kept: 1,
        decisions_purged: 9,
        decisions_person_removed: 1,
        decisions_outside_scope: 2,
        found_after_preview: 1,
        name_only_not_erased: 2,
        deleted_documents_purged: 2,
      });
      expect(within(dialog).getByText("Speaker · a person (2 emails, 1 name)")).toBeInTheDocument();
      expect(
        within(dialog).getByText(
          "22 documents rewritten · 312 turns removed · 3 titles rewritten · 9 decisions deleted · 1 decision kept with this person removed",
        ),
      ).toBeInTheDocument();
      expect(within(dialog).getByText("Deleted documents purged")).toBeInTheDocument();
      expect(within(dialog).getByText(/2 decisions that quote this person are in namespaces/)).toBeInTheDocument();
      // A writer does not see the Words kept out panel, so Details does not link to it.
      expect(within(dialog).queryByRole("button", { name: "Words kept out" })).toBeNull();
    });

    // Fails when a receipt field a person erasure answers is not shown, or a mirror's count
    // shows for a reader the server answered none.
    it("details a speaker erasure's receipt past its counts", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        copies_purged: 2,
        already_removed: 1,
        left_out: 3,
        code_rows_stripped: 4,
        matched_ids: [
          { kind: "github", id_sha256: "b".repeat(64), step: "supplied" },
          { kind: "slack", id_sha256: "c".repeat(64), step: "email" },
        ],
        mirror_lines: [
          { code: "acl-0123456789abcdef0123abcd", choice: "include", count: null },
          { code: "acl-fedcba9876543210fedcabcd", choice: "leave", count: null },
        ],
        upstream_holders: ["github"],
        held_outside: ["owner_raw_copy", "caller_kept_results"],
        unattributed: "The person's words inside a message are not erased.",
        scope_sentence: "This erasure covers the namespaces its preview searched.",
      });
      expect(
        within(dialog).getByText("2 erased from older versions · 1 already removed everywhere · 3 left out"),
      ).toBeInTheDocument();
      expect(within(dialog).getByText(/^4 rows without their text/)).toBeInTheDocument();
      expect(within(dialog).getByText("Mirror acl-0123456789abcdef0123abcd")).toBeInTheDocument();
      expect(within(dialog).getByText("included")).toBeInTheDocument();
      expect(within(dialog).getByText("left")).toBeInTheDocument();
      expect(
        within(dialog).getByText(
          "Loom holds no record of these: a table source owner's raw copy, results callers kept",
        ),
      ).toBeInTheDocument();
      expect(within(dialog).getByText("The person's words inside a message are not erased.")).toBeInTheDocument();
      expect(within(dialog).getByText("This erasure covers the namespaces its preview searched.")).toBeInTheDocument();
    });

    it("details a speaker erasure's derived records, the held ones waiting and its fixed lines", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        derived_erased: { document: 2, memory: 1, shadow: 0 },
        derived_scrubbed: { document: 0, memory: 3, shadow: 1 },
        derived_outside_scope: 1,
        held_derived: [{ namespace: "wiki", source_uri: "wiki://acme/notes" }],
        held_sentence: "Derived documents under a legal hold are cleared when the hold is released.",
        derived_line: "A derived record is judged against the person's words in its sources.",
      });
      expect(within(dialog).getByText("2 documents · 1 memory")).toBeInTheDocument();
      expect(within(dialog).getByText("3 memories · 1 shadow row")).toBeInTheDocument();
      expect(
        within(dialog).getByText(/1 derived record that quotes or names this person is in namespaces/),
      ).toBeInTheDocument();
      expect(within(dialog).getByText("wiki/wiki://acme/notes")).toBeInTheDocument();
      expect(
        within(dialog).getByText("Derived documents under a legal hold are cleared when the hold is released."),
      ).toBeInTheDocument();
      expect(
        within(dialog).getByText("A derived record is judged against the person's words in its sources."),
      ).toBeInTheDocument();
    });

    it("names the first held derived documents and counts the rest", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        derived_erased: { document: 0, memory: 0, shadow: 0 },
        held_derived: [{ namespace: "wiki", source_uri: "wiki://acme/notes" }],
        held_derived_total: 1201,
      });
      expect(within(dialog).getByText("wiki/wiki://acme/notes, and 1,200 more")).toBeInTheDocument();
    });

    // Fails when a platform admin's receipt hides the rows behind its mirrors, or a receipt
    // whose lines carry no figure (anyone else's), or a line that counts none, shows them.
    it("details the derived rows behind mirrors only when a receipt line carries them", async () => {
      const status = {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        derived_erased: { document: 0, memory: 0, shadow: 0 },
      };
      const dialog = await openDetails(SPEAKER_ROW, {
        ...status,
        mirror_lines: [
          { code: "acl-0123456789abcdef0123abcd", choice: "include", count: 0, derived: 2 },
          { code: "acl-fedcba9876543210fedcba98", choice: "leave", count: null, derived: 1 },
          { code: "acl-fedcba9876543210fedcabcd", choice: "leave", count: null, derived: 0 },
        ],
      });
      expect(within(dialog).getByText("Derived rows behind mirrors")).toBeInTheDocument();
      expect(
        within(dialog).getByText("acl-0123456789abcdef0123abcd: 2 · acl-fedcba9876543210fedcba98: 1"),
      ).toBeInTheDocument();
    });

    it("shows no derived rows behind mirrors on a receipt without the figure", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        derived_erased: { document: 0, memory: 0, shadow: 0 },
        mirror_lines: null,
      });
      expect(within(dialog).getByText("Derived records erased")).toBeInTheDocument();
      expect(within(dialog).queryByText("Derived rows behind mirrors")).toBeNull();
    });

    it("details a speaker erasure's namespaces reached and who erases what it left outside", async () => {
      const line = "An org-wide admin's confirmation erases these.";
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        decisions_outside_scope: 2,
        reached_namespaces: ["eng", "ops"],
        outside_left: 1,
        outside_line: line,
      });
      expect(within(dialog).getByText("eng, ops")).toBeInTheDocument();
      expect(within(dialog).getByText(line)).toBeInTheDocument();
      // Two counted outside, one recorded: the other was found by its key alone.
      expect(within(dialog).getByText(/2 decisions that quote this person are in namespaces/)).toHaveTextContent(
        /could not reach$/,
      );
      expect(within(dialog).getByText("Recorded for a later preview").nextSibling).toHaveTextContent(/^1$/);
    });

    it("says a speaker erasure recorded none of the copies it found by their keys alone", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        decisions_outside_scope: 1,
        outside_left: 0,
        outside_line: "An org-wide admin's confirmation erases these.",
      });
      expect(within(dialog).getByText("Recorded for a later preview").nextSibling).toHaveTextContent(/^0$/);
      expect(within(dialog).queryByText("Left outside")).not.toBeInTheDocument();
    });

    it("leaves a speaker erasure that recorded no copies to an org admin's erasure", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        decisions_outside_scope: 2,
      });
      expect(within(dialog).getByText(/2 decisions that quote this person are in namespaces/)).toHaveTextContent(
        "an org admin's erasure deletes them",
      );
      expect(within(dialog).queryByText("Left outside")).not.toBeInTheDocument();
    });

    it("ends a speaker erasure's details with what a user erasure erases, as served", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        user_erasure_sentence: USER_ERASURE,
      });
      expect(within(dialog).getByText(USER_ERASURE)).toBeInTheDocument();
    });

    it("takes a namespace admin from a speaker erasure's Details to the words it keeps out", async () => {
      signIn(["writer"], "admin");
      const dialog = await openDetails(SPEAKER_ROW, { ...userStatus(), scope_type: "speaker", scope_value: scope });
      await userEvent.click(within(dialog).getByRole("button", { name: "Words kept out" }));
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "Erasure details" })).toBeNull());
      await waitFor(() => expect(screen.getByRole("heading", { name: "Words kept out after erasures" })).toHaveFocus());
    });

    it("links no panel from a speaker erasure that did not reach the selected namespace", async () => {
      signIn(["writer"], "admin");
      const sales = JSON.stringify({ namespaces: ["sales"], identifiers: { emails: 1 } });
      const dialog = await openDetails(
        { ...SPEAKER_ROW, scope_value: sales },
        { ...userStatus(), scope_type: "speaker", scope_value: sales },
      );
      expect(within(dialog).getByText("Speaker · a person (1 email)")).toBeInTheDocument();
      expect(within(dialog).queryByRole("button", { name: "Words kept out" })).toBeNull();
    });

    it("offers an org admin no user erasure once a person erasure started", async () => {
      signIn(["org_admin"]);
      vi.mocked(speakerPreview).mockResolvedValueOnce({
        namespaces: [],
        preview_id: "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20",
        preview_sha256: "f".repeat(64),
        leads_with_unchecked: false,
        as_of: "2026-12-01T00:00:00",
        truncated: false,
        unchecked_namespaces: [],
      });
      vi.mocked(requestSpeakerErasure).mockResolvedValueOnce({ erasure_id: "e9", status: "in_progress" });
      render(<ErasuresPanel />);
      await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
      const choose = await screen.findByRole("dialog", { name: "Erase data" });
      await userEvent.click(within(choose).getByRole("radio", { name: "A person's words and items across sources" }));
      await userEvent.click(within(choose).getByRole("button", { name: "Continue" }));
      await userEvent.type(screen.getByLabelText("Email addresses"), "dana@acme.com");
      await userEvent.click(screen.getByRole("button", { name: "Preview" }));
      await userEvent.click(await screen.findByRole("button", { name: "Continue" }));
      await userEvent.type(screen.getByRole("textbox", { name: "Type erase to confirm." }), "erase");
      await userEvent.click(screen.getByRole("button", { name: "Erase" }));
      expect(await screen.findByRole("button", { name: "Erase data" })).toBeInTheDocument();
      expect(vi.mocked(toast).mock.calls.at(-1)).toEqual([
        "Erasure started; it shows below as in progress until it ends",
        "ok",
      ]);
      expect(screen.queryByRole("dialog", { name: "Erase data" })).toBeNull();
    });

    it("previews the name-only matches again on the speaker page, with the erasure's namespaces", async () => {
      signIn(["org_admin"]);
      const wide = JSON.stringify({ namespaces: ["ns1", "ns2"], identifiers: { emails: 1 } });
      const dialog = await openDetails(
        { ...SPEAKER_ROW, scope_value: wide },
        { ...userStatus(), scope_type: "speaker", scope_value: wide, name_only_not_erased: 2 },
      );
      expect(within(dialog).queryByText(/Preview again by name/)).toBeNull();
      await userEvent.click(within(dialog).getByRole("button", { name: "Preview again" }));
      expect(screen.queryByRole("dialog", { name: "Erasure details" })).toBeNull();
      expect(screen.getByRole("heading", { name: "Erase a person's words" })).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "Chosen namespaces" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "ns1" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "ns2" })).toBeChecked();
      expect(screen.getByLabelText("Email addresses")).toHaveValue("");
    });

    // Fails when the receipt hides a row added from the search, words a row otherwise than
    // the server does, hides the source holding a synced one upstream, a repository file's
    // follow-up or the namespaces reached for them, or its Preview again carries nothing.
    it("details a speaker erasure's added rows and previews them again, carrying the erasure", async () => {
      signIn(["writer"], "admin");
      const label = "reached only to erase rows added from the identifier search";
      const follow = "Follow up from this erasure's Preview again within 89 days of its request.";
      const clear = "current text no longer holds the person's identifiers or names: versions below it purged";
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        erasure_id: "e-7",
        scope_type: "speaker",
        scope_value: scope,
        added_rows_total: 3,
        added_rows: [
          {
            namespace: "wiki",
            key: "notes/a.md",
            kind: "document",
            label: "erased_whole",
            outcome: "erased",
            words: "erased with every version",
            repo_file: false,
            follow_up: "",
            source: "wiki-sync",
          },
          {
            namespace: "code",
            key: "README.md",
            kind: "document",
            label: "head_kept",
            outcome: "head_kept",
            words: "current text kept, versions below it purged",
            repo_file: true,
            follow_up: follow,
            source: "",
          },
          {
            namespace: "code",
            key: "NOTES.md",
            kind: "document",
            label: "head_clear",
            outcome: "erased",
            words: clear,
            repo_file: true,
            follow_up: "",
            source: "",
          },
        ],
        added_erased: { document: 1, memory: 0 },
        added_namespaces: ["wiki", "code"],
        added_namespaces_label: label,
      });
      expect(within(dialog).getByText(/3 rows · erased 1 document/)).toBeInTheDocument();
      expect(within(dialog).getByText("wiki/notes/a.md")).toBeInTheDocument();
      expect(within(dialog).getByText(/held upstream by wiki-sync/)).toBeInTheDocument();
      expect(within(dialog).getByText(/current text kept, versions below it purged/)).toBeInTheDocument();
      // A head found clear is worded by its label, never as a document erased whole.
      expect(within(dialog).getByText(new RegExp(clear))).toBeInTheDocument();
      expect(within(dialog).getByText(follow)).toBeInTheDocument();
      expect(within(dialog).getByText("wiki, code")).toBeInTheDocument();
      expect(within(dialog).getByText(label)).toBeInTheDocument();
      vi.mocked(speakerPreview).mockResolvedValueOnce({
        namespaces: [],
        preview_id: "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20",
        preview_sha256: "f".repeat(64),
        leads_with_unchecked: false,
        as_of: "2026-12-01T00:00:00",
        truncated: false,
        unchecked_namespaces: [],
      });
      await userEvent.click(within(dialog).getByRole("button", { name: "Preview again" }));
      await userEvent.type(screen.getByLabelText("Email addresses"), "ana@acme.com");
      await userEvent.click(screen.getByRole("button", { name: "Preview" }));
      await waitFor(() => expect(speakerPreview).toHaveBeenCalled());
      expect(vi.mocked(speakerPreview).mock.calls[0][1]).toMatchObject({ namespaces: ["ns1"], from_erasure: "e-7" });
    });

    // Fails when the receipt counts an added row it leaves out behind a grant it could not
    // read, or past the rows it lists, and gives no reason for the shorter list.
    it("shows the receipt's note of added rows a grant left out", async () => {
      signIn(["writer"], "admin");
      const unchecked = "erasure: added_rows_unchecked (a grant could not be read)";
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        added_rows_total: 2,
        added_rows: [
          {
            namespace: "wiki",
            key: "notes/a.md",
            kind: "document",
            label: "erased_whole",
            outcome: "erased",
            words: "erased with every version",
            repo_file: false,
            follow_up: "",
            source: "",
          },
        ],
        added_erased: { document: 2, memory: 0 },
        degraded: [unchecked],
      });
      expect(within(dialog).getByText(/2 rows · erased 2 documents/)).toBeInTheDocument();
      expect(within(dialog).getByText(`1 more ${ADDED_UNLISTED}`)).toBeInTheDocument();
      const notes = within(dialog).getByRole("status");
      expect(notes).toHaveTextContent("Part of this answer is missing:");
      expect(within(notes).getByText(unchecked)).toBeInTheDocument();
    });

    it("tells a namespace admin on another namespace to switch to the erasure's before previewing again", async () => {
      signIn(["writer"], "admin");
      const other = JSON.stringify({ namespaces: ["ns2"], identifiers: { emails: 1 } });
      const dialog = await openDetails(
        { ...SPEAKER_ROW, scope_value: other },
        { ...userStatus(), scope_type: "speaker", scope_value: other, name_only_not_erased: 2 },
      );
      expect(within(dialog).getByText(/Switch to ns2 to preview again/)).toBeInTheDocument();
      expect(within(dialog).queryByRole("button", { name: "Preview again" })).toBeNull();
    });

    it("lets a namespace admin preview again the erasure of the namespace they are on", async () => {
      signIn(["writer"], "admin");
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        name_only_not_erased: 2,
      });
      await userEvent.click(within(dialog).getByRole("button", { name: "Preview again" }));
      expect(screen.getByRole("heading", { name: "Erase a person's words" })).toBeInTheDocument();
      expect(screen.getByText("Namespace:")).toHaveTextContent("Namespace: ns1");
    });

    it("says the name-only line in words to a caller who may not preview a person's words", async () => {
      const dialog = await openDetails(SPEAKER_ROW, {
        ...userStatus(),
        scope_type: "speaker",
        scope_value: scope,
        name_only_not_erased: 2,
      });
      expect(within(dialog).getByText(/Preview again by name to include them/)).toBeInTheDocument();
      expect(within(dialog).queryByRole("button", { name: "Preview again" })).toBeNull();
    });

    it("offers a completed user erasure's words and items across sources, its email filled in", async () => {
      signIn(["org_admin"]);
      const dialog = await openDetails(
        { ...USER_ROW, scope_value: "dana@acme.com" },
        userStatus({ scope_value: "dana@acme.com" }),
      );
      await userEvent.click(
        within(dialog).getByRole("button", { name: "Also erase their words and items across sources…" }),
      );
      expect(screen.getByRole("heading", { name: "Erase a person's words" })).toBeInTheDocument();
      expect(screen.getByLabelText("Email addresses")).toHaveValue("dana@acme.com");
    });

    it("fills no email in for a user id that is not one, and offers nothing for a running user erasure", async () => {
      signIn(["org_admin"]);
      const dialog = await openDetails(USER_ROW, userStatus());
      await userEvent.click(
        within(dialog).getByRole("button", { name: "Also erase their words and items across sources…" }),
      );
      expect(screen.getByLabelText("Email addresses")).toHaveValue("");
      cleanup();
      const running = await openDetails(USER_ROW, userStatus({ status: "in_progress", verified_at: null }));
      expect(within(running).queryByRole("button", { name: /Also erase their words/ })).toBeNull();
    });
  });
});
