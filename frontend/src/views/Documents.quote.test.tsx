// "Check a quote" in the Library's document preview: offered for a document whose text was
// read, sent for that document at the revision the preview read, and started again empty
// for another document.
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Documents } from "./Documents";

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  listCollections: vi.fn(),
  getKnowledge: vi.fn(),
  fetchKnowledgePreview: vi.fn(),
  checkQuote: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));

const BILLING = {
  source_uri: "notes/billing.md",
  title: "Billing notes",
  original_filename: "",
  tags: [],
  has_blob: false,
};
const PLAN = { ...BILLING, source_uri: "notes/plan.md", title: "Plan" };
const QUOTE = "Invoices go out on Fridays.";

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

async function preview(title: string) {
  fireEvent.click(screen.getByRole("button", { name: `Preview ${title}` }));
  await settle();
  return screen.getByRole("dialog", { name: title });
}

describe("Check a quote in the document preview", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    api.listKnowledge.mockResolvedValue({ rows: [BILLING, PLAN], total: 2, next_cursor: null });
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    api.getKnowledge.mockImplementation(async (_place: unknown, uri: string) => ({
      found: true,
      content: QUOTE,
      source_uri: uri,
      revision: uri === BILLING.source_uri ? 4 : 1,
    }));
    api.checkQuote.mockResolvedValue({ verdict: "found", reason: "" });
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

  it("checks the quote against the previewed document at the revision the preview read", async () => {
    render(<Documents />);
    await settle();
    const dialog = await preview("Billing notes");
    // A viewer reads the document, so a viewer checks a quote of it.
    fireEvent.click(within(dialog).getByRole("button", { name: "Check a quote" }));
    fireEvent.change(within(dialog).getByLabelText("Quote"), { target: { value: QUOTE } });
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Check quote" }));
    });
    expect(api.checkQuote).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      "notes/billing.md",
      4,
      QUOTE,
      expect.any(AbortSignal),
    );
    // The line is counted in the text the preview read.
    expect(within(dialog).getByRole("status")).toHaveTextContent("starting on line 1 of 1 of the extracted text");
  });

  it("starts empty for another document", async () => {
    render(<Documents />);
    await settle();
    let dialog = await preview("Billing notes");
    fireEvent.click(within(dialog).getByRole("button", { name: "Check a quote" }));
    fireEvent.change(within(dialog).getByLabelText("Quote"), { target: { value: QUOTE } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await settle();
    dialog = await preview("Plan");
    const toggle = within(dialog).getByRole("button", { name: "Check a quote" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(within(dialog).getByLabelText("Quote")).toHaveValue("");
  });

  it("is not offered for a document whose text could not be read", async () => {
    api.getKnowledge.mockResolvedValue({ found: false, source_uri: BILLING.source_uri });
    render(<Documents />);
    await settle();
    const dialog = await preview("Billing notes");
    expect(within(dialog).queryByRole("button", { name: "Check a quote" })).not.toBeInTheDocument();
  });
});
