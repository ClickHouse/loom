// The Library's add-source dialog picks where the copies go: the place it opened from or a
// collection the person writes. Who can see the pick is read from the grants of the
// collection that exists and of each parent, a check answers for one pick and one audience,
// and Add reads the audience again and adds nothing when it changed or could not be read.
import { useMemo, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import type { CollectionEntry, GrantEntry } from "../api";
import { listConnections } from "../api/connections";
import { addKnowledgeSource, listKnowledgeSources, parseKnowledgeSourceLinks } from "../api/knowledgeSources";
import { repeatedTitles } from "../lib/collections";
import { ApiError } from "../lib/errors";
import { KIND_OPTIONS } from "../lib/knowledgeSources";
import { needsRole } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { entry } from "../test/libraryCollections";
import { AddSourceToDestination } from "./SourceDestination";

const api = vi.hoisted(() => ({ listGrants: vi.fn(), isAuthDisabled: vi.fn(() => false) }));
vi.mock("../api", async (load) => ({ ...(await load<typeof import("../api")>()), ...api }));
vi.mock("../api/connections", async (load) => ({
  ...(await load<typeof import("../api/connections")>()),
  listConnections: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
}));

const ORG = "acme";
const ME = "reader";
const LINK = "https://drive.google.com/file/d/selected-file/view";
const TEAM = entry("col-team", { title: "Team library" });
const RESEARCH = entry("col-research", { title: "Research", role: "writer" });
const SHARED = entry("col-shared", { title: "Shared", role: "viewer" });
const NOTES = entry("col-notes", { title: "Notes", role: "writer", parent: "col-shared" });
const ROWS = [TEAM, RESEARCH, SHARED, NOTES, entry("col-me-1a2b", { personal: true })];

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
const onAdded = vi.fn();
const onOpenPlace = vi.fn();

function Harness({
  list,
  opened,
  admin,
}: {
  list: ListState;
  opened: { namespace: string; label: string; noun: "collection" | "namespace" };
  admin: boolean;
}) {
  const [state, set] = useState(list);
  setList = set;
  // Memoized as the Library does: only a list read again gives new ones.
  const rows = useMemo(() => state.rows ?? [], [state.rows]);
  const repeated = useMemo(() => repeatedTitles(rows), [rows]);
  const byName = useMemo(() => new Map(rows.map((c) => [c.namespace, c])), [rows]);
  return (
    <AddSourceToDestination
      org={ORG}
      opened={opened}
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
      onOpenChange={() => {}}
      onAdded={onAdded}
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
      "Who can see it: You and bob · 2 people here",
      "Account: reader@example.com",
      "Access checked for 1 item. This check does not import documents.",
      "Of the people who can see Research:",
      "Everyone who can see this collection can read the copies. The provider's permissions are not checked.",
      "Only the files selected are imported.",
    ]);
    expect(await axeViolations(document.body)).toEqual([]);
    await userEvent.click(addButton());
    await waitFor(() =>
      expect(onAdded).toHaveBeenCalledWith("selected", { namespace: "col-research", title: "Research" }),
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
    // Check waits for the audience too: it is unread until Retry answers.
    expect(checkButton()).toBeDisabled();
    await userEvent.click(within(described()).getByRole("button", { name: "Retry" }));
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
    expect(sentTo().filter(([, dry]) => !dry)).toEqual([]);
    expect(onAdded).not.toHaveBeenCalled();
    // A parent the check found unread is the same audience at Add: that Add goes through.
    await check();
    await userEvent.click(addButton());
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("selected", { namespace: "col-notes", title: "Notes" }));
  });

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
    expect(screen.getByText("Not every collection is listed: there are more than the Library reads.")).toBeVisible();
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
      expect(reasonOf(radio)).toBe(needsRole("admin", "Research"));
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
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("selected", { namespace: "docs", title: "docs" }));
    expect(sentTo()).toEqual([
      ["docs", true],
      ["docs", false],
    ]);
    expect(api.listGrants).not.toHaveBeenCalled();
  });
});
