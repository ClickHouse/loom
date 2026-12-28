/**
 * A page store add that reads everything shared with its integration: the Workspace switch
 * replaces the page and database rows with the exclusion lists, counted live; the check
 * sends the workspace item and each exclusion; a database pasted where a data source
 * belongs is refused, and one click puts its data sources in its place. Edit items adds
 * exclusions beside the held ones, counted together.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  addKnowledgeSource,
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
} from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { sourceAddBody, sourceItemText, type KnowledgeSource, type SourceForm } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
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

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function open() {
  return render(
    <AddSourceDialog open onOpenChange={() => {}} {...NS} label="Acme/x" noun="repository" onAdded={vi.fn()} />,
  );
}

async function fillWorkspace(dataSources: string) {
  fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "wiki" } });
  fireEvent.change(screen.getByLabelText(/^Integration token/), { target: { value: "ntn_token_for_tests" } });
  fireEvent.click(screen.getByRole("switch", { name: "Workspace: everything shared with the integration" }));
  const user = userEvent.setup();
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
    useStore.setState({
      authed: true,
      identity: { ...NS, agent: "loom-ui" },
      whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
    });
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
