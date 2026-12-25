// A synced document's facets in the Library preview: the answer's `facets` reach the
// Properties panel's Facets block through the document's panels.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DocumentPanelsProps } from "../components/docs/DocumentPanels";
import { PropertiesPanel } from "../components/docs/PropertiesPanel";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { act, cleanup, render, screen, within } from "../test/rtl";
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
vi.mock("../api/stewardship", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/stewardship")>()),
  listStewardship: vi.fn(async () => ({ items: [] })),
}));
// The other panels read on their own and have their own tests: only the Properties panel,
// with the props the view passes, is drawn.
vi.mock("../components/docs/DocumentPanels", () => ({
  DocumentPanels: (p: DocumentPanelsProps) => (
    <PropertiesPanel properties={p.properties} facets={p.facets} place={p.place} sourceUri={p.sourceUri} />
  ),
}));

const URI = "https://tracker.example.com/acme/41";
const ROW = {
  namespace: "team",
  source_uri: URI,
  title: "Checkout fails",
  description: "",
  tags: ["source:tickets"],
  has_blob: false,
  ingested_at: "2026-12-01T10:00:00Z",
  chunk_count: 1,
  superseded: false,
};
const DOC = {
  found: true,
  source_uri: URI,
  title: ROW.title,
  content: "Checkout fails.",
  revision: 2,
  ingested_at: ROW.ingested_at,
  tags: ROW.tags,
  properties: null,
};

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

async function preview() {
  render(<Documents />);
  await settle();
  await userEvent.click(screen.getByRole("button", { name: "Preview Checkout fails" }));
  await settle();
  return screen.getByRole("dialog", { name: "Checkout fails" });
}

describe("The Library preview's facets", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({ rows: [ROW], next_cursor: null });
    api.fetchKnowledgePreview.mockResolvedValue(null);
    api.documentRevisions.mockResolvedValue([]);
    resetNamespaceRoleCache();
    localStorage.clear();
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "w", org: "acme", roles: ["WRITER"], namespaces: ["team"] },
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

  it("shows the Facets block of a synced document whose answer holds facets", async () => {
    api.getKnowledge.mockResolvedValue({ ...DOC, facets: { component: ["A"], severity: ["high"] } });
    const dialog = await preview();
    await userEvent.click(within(dialog).getByRole("button", { name: /^Properties/ }));
    const table = within(dialog).getByRole("table", { name: "Facets" });
    expect(within(table).getByRole("rowheader", { name: "component" })).toBeInTheDocument();
    expect(within(table).getByRole("cell", { name: "high" })).toBeInTheDocument();
  });

  it("shows no Facets block for an answer without facets", async () => {
    api.getKnowledge.mockResolvedValue(DOC);
    const dialog = await preview();
    expect(within(dialog).queryByRole("button", { name: /^Properties/ })).toBeNull();
    expect(within(dialog).queryByRole("table", { name: "Facets" })).toBeNull();
  });
});
