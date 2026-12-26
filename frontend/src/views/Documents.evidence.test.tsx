// The document preview's header says what a search hit of the document says: when the item
// was created at its source, where its copy was synced from and when that was last checked,
// and its source's grade. An unrated document and one from a server that sends none say
// nothing of them.
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { Documents } from "./Documents";

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  getKnowledge: vi.fn(),
  fetchKnowledgePreview: vi.fn(),
  searchKnowledge: vi.fn(),
  documentRevisions: vi.fn(),
  getDatasets: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
// The document's panels read on their own: their own tests cover them.
vi.mock("../components/docs/DocumentPanels", () => ({ DocumentPanels: () => null }));

const SOURCE_ID = "00000000-0000-0000-0000-00000000000a";
const URI = `source-doc:${SOURCE_ID}:${"9f".repeat(32)}`;
const ROWS = [
  {
    source_uri: URI,
    title: "Tide tables",
    description: "",
    tags: [],
    has_blob: false,
    ingested_at: "2026-12-01T10:00:00Z",
  },
];
const CHECKED = new Date(Date.now() - 3 * 3600 * 1000).toISOString();

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

async function openPreview(): Promise<HTMLElement> {
  history.replaceState(null, "", "/documents");
  render(<Documents />);
  await settle();
  fireEvent.click(screen.getByRole("button", { name: "Preview Tide tables" }));
  await settle();
  return screen.getByRole("dialog", { name: "Tide tables" });
}

describe("The document preview's evidence", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({ rows: ROWS, next_cursor: null });
    api.fetchKnowledgePreview.mockResolvedValue(null);
    api.documentRevisions.mockResolvedValue([]);
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "w", org: "acme", roles: ["VIEWER"], namespaces: ["team"] },
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      pendingDocSourceUri: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    history.replaceState(null, "", "/");
  });

  // Fails when the header leaves out a value `knowledge.get` served, or words it otherwise
  // than a hit of the document does.
  it("shows when the item was created, where it was synced from and its grade", async () => {
    api.getKnowledge.mockResolvedValue({
      found: true,
      source_uri: URI,
      title: "Tide tables",
      content: "The sluice opens two hours before the tide.",
      created_at: "2026-01-03T09:00:00Z",
      authority: "primary",
      text_owner: { kind: "source", source_name: SOURCE_ID },
      synced_from: { name: "wiki", kind: "notion", document_id: "page-1", synced_at: CHECKED, uploaded_by: "" },
    });
    const dialog = await openPreview();
    // The source's name as a hit of the copy says it, not the id its owner may hold.
    expect(dialog).toHaveTextContent("Synced from wiki");
    expect(dialog).toHaveTextContent("Created");
    expect(
      within(dialog)
        .getAllByRole("time")
        .map((t) => t.getAttribute("datetime")),
    ).toContain("2026-01-03T09:00:00.000Z");
    expect(dialog).toHaveTextContent("Checked 3h ago");
    expect(within(dialog).getByText("Authority: primary")).toBeVisible();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails when an unrated document is badged, or a document with no origin or creation
  // time is given one.
  it("says nothing of a grade, an origin or a creation time the read did not serve", async () => {
    api.getKnowledge.mockResolvedValue({
      found: true,
      source_uri: URI,
      title: "Tide tables",
      content: "Text.",
      created_at: null,
      authority: "unrated",
      synced_from: null,
    });
    const dialog = await openPreview();
    expect(dialog).not.toHaveTextContent("Authority");
    expect(dialog).not.toHaveTextContent("Created");
    expect(dialog).not.toHaveTextContent("Checked");
    expect(dialog).not.toHaveTextContent("Synced from");
  });

  // Fails when a repository's file reads as a source's copy: named by the origin a hit of it
  // carries (`repo:<id>`) rather than its repository, or given a check time it never has.
  it("names a repository's file by its repository, with no check time", async () => {
    api.getKnowledge.mockResolvedValue({
      found: true,
      source_uri: URI,
      title: "Tide tables",
      content: "Text.",
      created_at: null,
      authority: "unrated",
      text_owner: { kind: "repository", repo: "r-1", repo_name: "acme-site", repo_path: "README.md" },
      synced_from: { name: "repo:r-1", kind: "repo_file", document_id: "", synced_at: "", uploaded_by: "" },
    });
    const dialog = await openPreview();
    expect(dialog).toHaveTextContent("Mirrored from acme-site");
    expect(dialog).not.toHaveTextContent("Synced from");
    expect(dialog).not.toHaveTextContent("Last check unknown");
    expect(dialog).not.toHaveTextContent("Checked");
  });
});
