// "Schema check" in the Library's document preview: offered for a document whose text was
// read, read only when a person opens it, for that document in the place its row lives in,
// and kept open for the next document.
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSchemaCheck } from "../api/schemaChecks";
import type { SchemaCheckProps } from "../flows/SchemaCheckPanel";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Documents } from "./Documents";

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  listCollections: vi.fn(),
  getKnowledge: vi.fn(),
  fetchKnowledgePreview: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
vi.mock("../api/schemaChecks", () => ({ getSchemaCheck: vi.fn(), runSchemaCheck: vi.fn() }));
// The panel as it is, with what the preview handed it kept for the test.
const handed = vi.hoisted(() => ({ props: [] as SchemaCheckProps[] }));
vi.mock("../flows/SchemaCheckPanel", async (importOriginal) => {
  const real = await importOriginal<typeof import("../flows/SchemaCheckPanel")>();
  return {
    SchemaCheckPanel: (props: SchemaCheckProps) => {
      handed.props.push(props);
      return <real.SchemaCheckPanel {...props} />;
    },
  };
});

const BILLING = {
  source_uri: "notes/billing.md",
  title: "Billing notes",
  original_filename: "",
  tags: [],
  has_blob: false,
};
const PLAN = { ...BILLING, source_uri: "notes/plan.md", title: "Plan" };
const SHA = "c".repeat(64);
const PLACE = { org: "acme", namespace: "team" };
// How long a wait on an element may take: the list and the preview each make a read.
const WAIT = { timeout: 10_000 };

/** The preview dialog of a listed document, once the preview has read its text. */
async function preview(title: string) {
  fireEvent.click(await screen.findByRole("button", { name: `Preview ${title}` }, WAIT));
  const dialog = await screen.findByRole("dialog", { name: title }, WAIT);
  await within(dialog).findByText("No original file preserved", {}, WAIT);
  return dialog;
}

describe("Schema check in the document preview", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    sessionStorage.clear();
    handed.props.length = 0;
    api.listKnowledge.mockResolvedValue({ rows: [BILLING, PLAN], total: 2, next_cursor: null });
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    api.getKnowledge.mockImplementation(async (_place: unknown, uri: string) => ({
      found: true,
      content: "Billing.",
      source_uri: uri,
      doc_id: uri === BILLING.source_uri ? "doc-billing" : "doc-plan",
      revision: uri === BILLING.source_uri ? 4 : 1,
      content_sha256: SHA,
    }));
    vi.mocked(getSchemaCheck).mockResolvedValue({ found: false, item: null, results: [], next_before: null });
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "v", org: "acme", roles: ["VIEWER"], namespaces: ["team"] },
      myNamespaces: [{ namespace: "team", role: "viewer", status: "active", kind: "memory" } as never],
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
    });
    history.replaceState(null, "", "/library");
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails when opening a document reads its check, when the check is read in another place
  // or under another name than the row's, or when the panel loses the write the preview read.
  it("the preview offers Schema check and reads when it is opened", async () => {
    render(<Documents />);
    const dialog = await preview("Billing notes");
    const heading = within(dialog).getByRole("button", { name: "Schema check" });
    expect(heading).toHaveAttribute("aria-expanded", "false");
    expect(getSchemaCheck).not.toHaveBeenCalled();
    fireEvent.click(heading);
    expect(heading).toHaveAttribute("aria-expanded", "true");
    expect(await within(dialog).findByText("No schema check is attached.", {}, WAIT)).toBeVisible();
    expect(getSchemaCheck).toHaveBeenCalledTimes(1);
    expect(getSchemaCheck).toHaveBeenCalledWith(
      PLACE,
      { kind: "document", uri: "notes/billing.md" },
      { signal: expect.any(AbortSignal) },
    );
    expect(handed.props.at(-1)?.read).toEqual({
      sha: SHA,
      write: { kind: "document", docId: "doc-billing", revision: 4 },
    });
  });

  // Fails when the choice is kept per document, or not kept at all.
  it("an open section is remembered for the next document", async () => {
    render(<Documents />);
    let dialog = await preview("Billing notes");
    fireEvent.click(within(dialog).getByRole("button", { name: "Schema check" }));
    await within(dialog).findByText("No schema check is attached.", {}, WAIT);
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    dialog = await preview("Plan");
    expect(within(dialog).getByRole("button", { name: "Schema check" })).toHaveAttribute("aria-expanded", "true");
    await waitFor(() =>
      expect(getSchemaCheck).toHaveBeenLastCalledWith(
        PLACE,
        { kind: "document", uri: "notes/plan.md" },
        { signal: expect.any(AbortSignal) },
      ),
    );
    expect(getSchemaCheck).toHaveBeenCalledTimes(2);
    // Closed again, the next document reads nothing.
    fireEvent.click(within(dialog).getByRole("button", { name: "Schema check" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    dialog = await preview("Billing notes");
    expect(within(dialog).getByRole("button", { name: "Schema check" })).toHaveAttribute("aria-expanded", "false");
    expect(getSchemaCheck).toHaveBeenCalledTimes(2);
  });

  it("is not offered for a document whose text could not be read", async () => {
    api.getKnowledge.mockResolvedValue({ found: false, source_uri: BILLING.source_uri });
    render(<Documents />);
    const dialog = await preview("Billing notes");
    expect(within(dialog).queryByRole("button", { name: "Schema check" })).not.toBeInTheDocument();
  });
});
