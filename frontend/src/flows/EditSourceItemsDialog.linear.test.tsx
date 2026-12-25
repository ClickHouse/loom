/**
 * A tracker source's teams in the edit dialog: each team, or the workspace, lists its own
 * data sets; Save sends a changed one again with its whole `include`, and customer
 * requests are offered only once `namespace.get` answers the place restricted. Its archived
 * issues choice is sent once changed; who reads its private teams is shown with no control,
 * since only a new source changes it.
 */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getNamespace } from "../api";
import { listKnowledgeSources, parseKnowledgeSourceLinks, updateKnowledgeSource } from "../api/knowledgeSources";
import {
  ARCHIVED_WORDS,
  PRIVATE_TEAMS_WORDS,
  type KnowledgeSource,
  type KnowledgeSourceKindOptions,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations, unlabeledControls } from "../test/axe";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";

vi.mock("../api", async (load) => ({
  ...(await load<typeof import("../api")>()),
  getNamespace: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));

const NS = { org: "acme", namespace: "eng" };
const ENG = { type: "team", id: "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10" };
const OPS = { type: "team", id: "1c7f2b63-4d2f-4b68-8e2c-6a3b0f8d5e21", include: ["issues", "customer_requests"] };
const SOURCE: KnowledgeSource = {
  name: "tracker",
  kind: "linear",
  credential_mode: "shared",
  access: "namespace",
  items: [ENG, OPS],
  include: ["issues", "projects", "project_updates", "documents", "customer_requests"],
  config: {},
  created_by: "",
  created_at: "",
  teams: [
    { id: ENG.id, key: "ENG", name: "Engineering", status: "ok", private: false },
    { id: OPS.id, key: "OPS", name: "Operations", status: "ok", private: false },
  ],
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
};

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
  });
  vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({ links: [] });
  vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [SOURCE] });
  vi.mocked(updateKnowledgeSource).mockResolvedValue({
    name: "tracker",
    items: [ENG, OPS],
    include: [],
    config: {},
    added: [],
    removed: [],
    probe: { documents: 0, more: false, sample: [] },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function classified(classification: "standard" | "restricted") {
  vi.mocked(getNamespace).mockResolvedValue({ namespace: NS.namespace, classification } as Awaited<
    ReturnType<typeof getNamespace>
  >);
}

function open(source: KnowledgeSource = SOURCE) {
  render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={vi.fn()} onUpdated={vi.fn()} />);
}

/** The source as an entry answers its options: archived issues kept, and `over`. */
function withOptions(over: KnowledgeSourceKindOptions): KnowledgeSource {
  return {
    ...SOURCE,
    kind_options: { author_tags: null, archived: "keep", private_teams: null, private_teams_attested: null, ...over },
  };
}

const sets = (team: string) => within(screen.getByRole("group", { name: `Data sets of Team ${team}` }));

describe("EditSourceItemsDialog for a tracker source of teams", () => {
  it("sends a team whose data sets changed again with its whole include", async () => {
    classified("restricted");
    open();
    await waitFor(() =>
      expect(sets("Operations (OPS)").getByRole("checkbox", { name: "Customer requests" })).toBeChecked(),
    );
    expect(sets("Engineering (ENG)").getByRole("checkbox", { name: "Projects" })).toBeChecked();
    await userEvent.click(sets("Engineering (ENG)").getByRole("checkbox", { name: "Projects" }));
    expect(unlabeledControls(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText(/data sets changed for 1 item/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "tracker", {
      add_items: [{ ...ENG, include: ["issues", "project_updates", "documents"] }],
    });
  });

  it("offers no customer requests on a standard place and leaves them out of what it sends", async () => {
    classified("standard");
    open();
    await waitFor(() => expect(getNamespace).toHaveBeenCalled());
    expect(sets("Operations (OPS)").queryByRole("checkbox", { name: "Customer requests" })).toBeNull();
    await userEvent.click(sets("Operations (OPS)").getByRole("checkbox", { name: "Projects" }));
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    await userEvent.click(await screen.findByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "tracker", {
      add_items: [{ ...OPS, include: ["issues", "projects"] }],
    });
  });

  it("refuses a team left with no data set", async () => {
    classified("restricted");
    open();
    const eng = sets("Engineering (ENG)");
    for (const name of ["Issues and their comments", "Projects", "Project updates", "Project documents"])
      await userEvent.click(eng.getByRole("checkbox", { name }));
    expect(screen.getByText("Each team or workspace reads at least one data set.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
  });
});

describe("EditSourceItemsDialog for a tracker source's lifecycle options", () => {
  it("sends the archived issues choice once it changes", async () => {
    classified("restricted");
    open(withOptions({}));
    expect(screen.getByRole("radio", { name: ARCHIVED_WORDS.keep })).toBeChecked();
    await userEvent.click(screen.getByRole("radio", { name: ARCHIVED_WORDS.retire }));
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText(/archived issues retired/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "tracker", {
      kind_options: { archived: "retire" },
    });
  });

  it.each([
    [null, PRIVATE_TEAMS_WORDS.leftOut, PRIVATE_TEAMS_WORDS.change],
    [{ access: "members" as const }, PRIVATE_TEAMS_WORDS.members, PRIVATE_TEAMS_WORDS.change],
    [
      { access: "namespace" as const },
      PRIVATE_TEAMS_WORDS.namespace,
      // The edit view shows no attestation, so the note names the statement it withdraws.
      "with the statement that every reader of the namespace may read the private teams' issues; to withdraw the statement, remove the source",
    ],
  ])("shows private teams %j read-only, with how to change them", async (stored, words, how) => {
    classified("restricted");
    open(withOptions({ private_teams: stored, private_teams_attested: stored?.access === "namespace" ? true : null }));
    // By its label: the note under it can repeat the words.
    expect(screen.getByText(`${PRIVATE_TEAMS_WORDS.legend}:`).closest("p")).toHaveTextContent(
      `${PRIVATE_TEAMS_WORDS.legend}: ${words}`,
    );
    expect(screen.getByText(how, { exact: false })).toBeVisible();
    expect(screen.queryByText(PRIVATE_TEAMS_WORDS.fixed, { exact: false })).toBeNull();
    for (const name of [PRIVATE_TEAMS_WORDS.leaveOut, PRIVATE_TEAMS_WORDS.members, PRIVATE_TEAMS_WORDS.namespace])
      expect(screen.queryByRole("radio", { name })).toBeNull();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("shows neither for a source whose entry answers no lifecycle option", async () => {
    classified("restricted");
    open();
    await waitFor(() => expect(getNamespace).toHaveBeenCalled());
    expect(screen.queryByRole("radio", { name: ARCHIVED_WORDS.keep })).toBeNull();
    expect(screen.queryByText(`${PRIVATE_TEAMS_WORDS.legend}:`, { exact: false })).toBeNull();
    expect(screen.queryByText(PRIVATE_TEAMS_WORDS.change)).toBeNull();
  });
});
