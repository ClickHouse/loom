/**
 * A page store add that reads everything shared with its integration: the Workspace switch
 * replaces the page and database rows with the exclusion lists, counted live; the check
 * sends the workspace item and each exclusion; a database pasted where a data source
 * belongs is refused, and one click puts its data sources in its place. Edit items adds
 * exclusions beside the held ones, counted together. Who reads offers the paths the check
 * answered, observed access only once the kind proved person listing; the acknowledgement
 * lists the top-level pages with their page counts beside the reader count; and an add
 * refused for naming no path shows the server's text.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import {
  addKnowledgeSource,
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
} from "../api/knowledgeSources";
import { NARROWER_NOT_REPORTED } from "../components/ExposureRoots";
import { ApiError } from "../lib/errors";
import {
  sourceAddBody,
  sourceItemText,
  type KnowledgeSource,
  type PathOffer,
  type SourceExposure,
  type SourceForm,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { repositoryText } from "../test/opNames";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";
import { AddSourceDialog } from "./KnowledgeSourceDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
  updateKnowledgeSource: vi.fn(),
  inspectKnowledgeSource: vi.fn(async () => {
    throw new Error("unread");
  }),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "code-x" };
const DS = "33333333-3333-4333-8333-333333333333";
const DS_LINK = `https://www.notion.so/acme/Rows-${DS.replaceAll("-", "")}?v=1`;
const DB = "22222222-2222-4222-8222-222222222222";
const DB_LINK = `https://www.notion.so/acme/Tasks-${DB.replaceAll("-", "")}`;
const HELD = ["44444444-4444-4444-8444-444444444444", "55555555-5555-4555-8555-555555555555"];
const PERSON = "66666666-6666-4666-8666-666666666666";

// An admin of the org, signed in, to whom Add a source offers a connected account beside
// the shared credential each case picks.
beforeEach(() => {
  useStore.setState({
    authed: true,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ authed: false, whoami: null });
});

function open() {
  return render(
    <AddSourceDialog open onOpenChange={() => {}} {...NS} label="Acme/x" noun="repository" onAdded={vi.fn()} />,
  );
}

async function fillWorkspace(dataSources: string) {
  fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
  fireEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "wiki" } });
  fireEvent.change(screen.getByLabelText(/^Integration token/), { target: { value: "ntn_token_for_tests" } });
  fireEvent.click(screen.getByRole("switch", { name: "Workspace: everything shared with the integration" }));
  const user = userEvent.setup();
  expect(screen.getByText(/every collection reader can read every imported page/)).toBeInTheDocument();
  await user.click(screen.getByRole("textbox", { name: "Excluded data sources (one per line)" }));
  await user.paste(dataSources);
}

const probed = (dryRun: boolean) => ({
  name: "wiki",
  kind: "notion",
  namespace: NS.namespace,
  config: {},
  probe: { documents: 40, more: true, sample: ["Handbook"] },
  dry_run: dryRun,
  access_rule: { reader_policy: "collection_wide", reason: "", stores_copy: true, later_matches: true, limits: [] },
});

describe("a page store workspace add", () => {
  it("replaces the page rows with the exclusion lists and sends the workspace item", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => probed(dryRun));
    const { container } = open();
    await fillWorkspace(DS_LINK);
    expect(screen.queryByRole("textbox", { name: /^Pages/ })).toBeNull();
    expect(screen.queryByText("Select content")).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "Excluded creators (one per line)" }), {
      target: { value: PERSON },
    });
    expect(screen.getByText("2 of 100 exclusions")).toBeInTheDocument();
    expect(screen.getByText("Paste the data source's link or id.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(1));
    const sent = vi.mocked(addKnowledgeSource).mock.calls[0]?.[1] as SourceForm;
    const items = (sourceAddBody(NS.org, NS.namespace, sent, true) as { items?: unknown }).items;
    expect(items).toEqual([
      { type: "workspace" },
      { type: "exclude_data_source", id: DS_LINK },
      { type: "exclude_creator", id: PERSON },
    ]);
    // The stored items, as the list answers them, read as the CLI lists them.
    const stored = [{ type: "workspace" }, { type: "exclude_data_source", id: DS }];
    expect(stored.map(sourceItemText)).toEqual(["Whole workspace", `Excluded data source ${DS}`]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("puts a database's data sources in the place of its pasted link", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "BAD_CONFIG",
        message: `exclude_data_source ${DB}: a database's id; exclude its data sources: ${HELD.join(", ")}`,
        detail: { reason: "database_not_data_source", database: DB, data_sources: HELD },
      }),
    );
    open();
    await fillWorkspace(`${DS}\n${DB_LINK}`);
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("This is a database: exclude its data sources instead")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Exclude its 2 data sources" }));
    const rows = screen.getByRole("textbox", { name: "Excluded data sources (one per line)" }) as HTMLTextAreaElement;
    expect(rows.value.split("\n")).toEqual([DS, ...HELD]);
    expect(screen.queryByText("This is a database: exclude its data sources instead")).toBeNull();
    expect(screen.getByText("3 of 100 exclusions")).toBeInTheDocument();
  });
});

describe("a page store workspace source's items", () => {
  const source: KnowledgeSource = {
    name: "wiki",
    kind: "notion",
    credential_mode: "shared",
    access: "namespace",
    items: [{ type: "workspace" }, { type: "exclude_data_source", id: DS }],
    config: {},
    created_by: "",
    created_at: "",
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

  it("adds exclusions beside the held ones, counted together", async () => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({ links: [] });
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [source] });
    vi.mocked(updateKnowledgeSource).mockResolvedValue({
      name: "wiki",
      items: [...(source.items ?? []), { type: "exclude_creator", id: PERSON }],
      include: [],
      config: {},
      added: [],
      removed: [],
      probe: { documents: 0, more: false, sample: [] },
    });
    render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={vi.fn()} onUpdated={vi.fn()} />);
    expect(screen.getByText(`Excluded data source ${DS}`)).toBeInTheDocument();
    fireEvent.change(screen.getByRole("textbox", { name: "Excluded creators (one per line)" }), {
      target: { value: PERSON.replaceAll("-", "") },
    });
    expect(screen.getByText("2 of 100 exclusions")).toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText(/1 exclusion to add/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "wiki", {
      add_items: [{ type: "exclude_creator", id: PERSON }],
    });
  });
});

// The server's refusal of an add that names no permission path, by case, or null in a
// frontend-only checkout, whose fallback holds the same offers.
type PathCase = { paths: PathOffer[]; message: string };
let REFUSED: { cases: Record<string, PathCase> } | null = null;
beforeAll(async () => {
  const raw = await repositoryText("sdk", "testdata/refusals/permission_path_missing.json");
  REFUSED = raw === null ? null : JSON.parse(raw);
});
const COLLECTION_WIDE: PathOffer = { access: "namespace", needs_ack: true, word: "" };
const OBSERVED: PathOffer = { access: "observed", needs_ack: false, word: "person_listing" };
const pathCase = (key: "observed_offered" | "observed_unproven"): PathCase =>
  REFUSED?.cases[key] ?? {
    paths: key === "observed_offered" ? [COLLECTION_WIDE, OBSERVED] : [COLLECTION_WIDE],
    message: `refusal ${key}`,
  };

describe("a shared page store add's Who reads", () => {
  const HASH = "c".repeat(64);
  const EXPOSURE: SourceExposure = {
    roots: [
      { id: "11111111111111111111111111111111", title: "Handbook", kind: "page", items: 120 },
      { id: DS, title: "Team notes", kind: "data_source", items: 30 },
    ],
    more_roots: 2,
    other: 5,
    counted: 157,
    complete: true,
    narrower: "not_reported",
    flagged: [],
  };
  const checked = (paths: PathOffer[]) => ({
    ...probed(true),
    paths,
    exposure: EXPOSURE,
    reader_count: 12,
    ack_hash: HASH,
  });
  const ACK = /^I acknowledge that every reader of this repository reads these copies$/;

  async function check(paths: PathOffer[]) {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? checked(paths) : probed(false),
    );
    const view = open();
    await fillWorkspace(DS_LINK);
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByRole("radiogroup", { name: "Who reads" });
    return view;
  }

  it.each([
    ["observed_offered", ["Collection-wide", "Observed"], ["namespace", "observed"]],
    ["observed_unproven", ["Collection-wide"], ["namespace"]],
  ] as const)("offers the check's paths alone (%s)", async (key, words, values) => {
    await check(pathCase(key).paths);
    const radios = within(screen.getByRole("radiogroup", { name: "Who reads" })).getAllByRole("radio");
    expect(radios.map((r) => r.getAttribute("aria-label"))).toEqual(words);
    expect(radios.map((r) => (r as HTMLInputElement).value)).toEqual(values);
  });

  it("lists the top-level pages with their page counts beside the readers, and sends the hash", async () => {
    const { container } = await check(pathCase("observed_offered").paths);
    fireEvent.click(screen.getByRole("radio", { name: "Collection-wide" }));
    const table = screen.getByRole("table", { name: "What the integration exposes" });
    const rows = within(table)
      .getAllByRole("row")
      .map((r) => Array.from(r.children, (c) => c.textContent));
    expect(rows).toEqual([
      ["Top-level page or data source", "Pages"],
      ["Handbook", "120"],
      ["Team notes", "30"],
    ]);
    expect(screen.getByText("and 2 more at the top level")).toBeInTheDocument();
    expect(screen.getByText("5 pages under no top-level page the check reached")).toBeInTheDocument();
    expect(screen.getByText(NARROWER_NOT_REPORTED)).toBeInTheDocument();
    expect(screen.getByText(/12 readers now/)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: ACK }));
    fireEvent.click(add);
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(vi.mocked(addKnowledgeSource).mock.calls[1]?.[3]).toBe(HASH);
  });

  it("shows the server's refusal of an add that names no path in its own words", async () => {
    const refused = pathCase("observed_unproven");
    await check(refused.paths);
    vi.mocked(addKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: refused.message,
        detail: { reason: "permission_path_missing", paths: refused.paths },
      }),
    );
    expect(screen.getByRole("radio", { name: "Collection-wide" })).toBeChecked();
    fireEvent.click(screen.getByRole("checkbox", { name: ACK }));
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(refused.message);
  });
});
