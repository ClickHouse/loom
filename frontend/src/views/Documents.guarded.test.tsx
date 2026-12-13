import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { ToastViewport } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { Documents } from "./Documents";

// The Library's writes over a document are guarded by the revision the person opened: a
// row's Delete by the revision read as it is confirmed, a Replace from the preview by the
// revision the preview loaded. A conflict stores nothing and says what is live instead.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  deleteKnowledge: vi.fn(),
  liveRevision: vi.fn(async () => 3),
  addKnowledge: vi.fn(),
  getKnowledge: vi.fn(async () => ({ found: true, source_uri: "docs/refunds.md", content: "text", revision: 7 })),
  fetchKnowledgePreview: vi.fn(async () => null),
  documentRevisions: vi.fn(async () => null),
  knowledgeFormats: vi.fn(async () => null),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const ROW = {
  source_uri: "docs/refunds.md",
  title: "Refund escalation",
  description: "",
  tags: [],
  ingested_at: "2026-09-28T12:00:00Z",
  chunk_count: 3,
  superseded: false,
  has_blob: false,
  blob_size: 0,
  blob_content_type: "",
  original_filename: "",
};
const PLACE = { org: "acme", namespace: "team" };

async function deleteRow() {
  const { container } = render(
    <>
      <ToastViewport />
      <Documents />
    </>,
  );
  await screen.findByText("Refund escalation");
  await userEvent.click(screen.getByRole("button", { name: "Actions for Refund escalation" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
  return container;
}

describe("Library writes guarded by the revision opened", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({ rows: [ROW], next_cursor: null });
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      whoami: { authenticated: false },
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null });
    history.replaceState(null, "", "/");
  });

  it("a delete the document moved past deletes nothing, says what is live and reloads it", async () => {
    api.deleteKnowledge.mockResolvedValue({
      outcome: "conflict",
      revision: 4,
      current: { revision: 4, content_sha256: "c", actor: "human:dana", written_at: "2026-12-12T10:04:00Z" },
    });
    await deleteRow();
    const dialog = await screen.findByRole("dialog", { name: "Not deleted" });
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "docs/refunds.md changed since you opened it. Nothing was deleted.",
    );
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Live now: revision 4 by dana (person)");
    expect(api.deleteKnowledge).toHaveBeenCalledWith(PLACE, "docs/refunds.md", { expected_revision: 3 });
    expect(screen.queryByText("Deleted docs/refunds.md")).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
    const reads = api.listKnowledge.mock.calls.length;
    await userEvent.click(within(dialog).getByRole("button", { name: "Reload" }));
    // The list is read again and the document opens as it is now.
    await waitFor(() => expect(api.listKnowledge.mock.calls.length).toBeGreaterThan(reads));
    await waitFor(() => expect(api.getKnowledge).toHaveBeenCalledWith(PLACE, "docs/refunds.md", {}));
    expect(screen.queryByRole("dialog", { name: "Not deleted" })).toBeNull();
  });

  it("a delete whose revision cannot be read deletes nothing", async () => {
    api.liveRevision.mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    await deleteRow();
    expect(await screen.findByText(/^Delete failed: /)).toBeInTheDocument();
    expect(api.deleteKnowledge).not.toHaveBeenCalled();
  });

  it("a delete that stood is guarded by the revision read as it was confirmed", async () => {
    api.deleteKnowledge.mockResolvedValue({ outcome: "deleted", revision: 0 });
    const page = await deleteRow();
    expect(await screen.findByText("Deleted docs/refunds.md")).toBeInTheDocument();
    expect(api.deleteKnowledge).toHaveBeenCalledWith(PLACE, "docs/refunds.md", { expected_revision: 3 });
    expect(screen.queryByRole("dialog", { name: "Not deleted" })).toBeNull();
    expect(await axeViolations(page)).toEqual([]);
  });

  it("Edit content in the preview writes over the revision the preview loaded", async () => {
    api.addKnowledge.mockResolvedValue({
      doc_id: "d",
      chunks_created: 1,
      embedding_model: "m",
      embedding_dim: 1,
      outcome: "published",
      revision: 8,
    });
    render(<Documents />);
    await userEvent.click(await screen.findByRole("button", { name: "Preview Refund escalation" }));
    const preview = await screen.findByRole("dialog");
    await waitFor(() => expect(api.getKnowledge).toHaveBeenCalled());
    await userEvent.click(within(preview).getByRole("button", { name: "Edit content" }));
    const replace = await screen.findByRole("dialog", { name: "Replace content" });
    await userEvent.click(within(replace).getByRole("tab", { name: "Paste text" }));
    await userEvent.type(within(replace).getByLabelText("Content"), "Refunds go to the lead.");
    await userEvent.click(within(replace).getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(api.addKnowledge).toHaveBeenCalled());
    expect(api.addKnowledge.mock.calls[0][1]).toMatchObject({ source_uri: "docs/refunds.md", expected_revision: 7 });
    expect(api.liveRevision).not.toHaveBeenCalled();
  });
});
