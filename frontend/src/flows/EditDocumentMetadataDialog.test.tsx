/**
 * Edit details: a save that committed with only lists and search behind closes the dialog and
 * reads the list again, as after a success; a failure keeps the dialog open. The edit is
 * guarded by the revision read as the dialog opens, and a conflict stores nothing.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  updateKnowledgeMetadata: vi.fn(),
  liveRevision: vi.fn(async () => 3),
}));

import { liveRevision, updateKnowledgeMetadata, type KnowledgeEntry } from "../api";
import { ToastViewport } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { EditDocumentMetadataDialog } from "./EditDocumentMetadataDialog";

const ENTRY = {
  source_uri: "docs/refunds.md",
  title: "Refunds",
  description: "",
  tags: [],
} as unknown as KnowledgeEntry;

async function mount() {
  const onSaved = vi.fn();
  const onOpenChange = vi.fn();
  const onReload = vi.fn();
  render(
    <>
      <ToastViewport />
      <EditDocumentMetadataDialog
        open
        onOpenChange={onOpenChange}
        identity={{ org: "acme", namespace: "team" }}
        entry={ENTRY}
        onSaved={onSaved}
        onReload={onReload}
      />
    </>,
  );
  fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Refund escalation" } });
  const save = screen.getByRole("button", { name: "Save" });
  // Save waits for the revision the edit is guarded by.
  await waitFor(() => expect(save).toBeEnabled());
  fireEvent.click(save);
  return { onSaved, onOpenChange, onReload };
}

describe("EditDocumentMetadataDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("closes and reads the list again on a save that committed with only search behind", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(
      new ApiError({ status: 503, code: "PUBLICATION_PENDING", detail: { retryable: false } }),
    );
    const { onSaved, onOpenChange } = await mount();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(await screen.findByText(/^Done, but lists and search have not caught up yet/)).toBeInTheDocument();
  });

  it("stays open on a failure", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    const { onSaved, onOpenChange } = await mount();
    // The failure is said: only then is it known that nothing closed.
    expect(await screen.findByText(/^Save failed: /)).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });

  it("saves over the revision read as it opened", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({
      updated: true,
      title: "Refund escalation",
      description: "",
      tags: [],
      chunks_reindexed: 0,
      outcome: "updated",
      revision: 3,
    });
    const { onSaved, onOpenChange } = await mount();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(liveRevision).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, "docs/refunds.md", expect.anything());
    expect(vi.mocked(updateKnowledgeMetadata).mock.calls[0][2]).toMatchObject({
      title: "Refund escalation",
      expected_revision: 3,
    });
  });

  it("a document no write numbered is edited without a guard", async () => {
    vi.mocked(liveRevision).mockResolvedValueOnce(0);
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({
      updated: true,
      title: "Refund escalation",
      description: "",
      tags: [],
      chunks_reindexed: 0,
    });
    const { onOpenChange } = await mount();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect("expected_revision" in vi.mocked(updateKnowledgeMetadata).mock.calls[0][2]).toBe(false);
  });

  it("a revision written since stores nothing, keeps the edit and offers Reload", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({
      updated: false,
      title: "Refunds",
      description: "",
      tags: [],
      chunks_reindexed: 0,
      outcome: "conflict",
      revision: 4,
      current: { revision: 4, content_sha256: "c", actor: "process:ci-bot", written_at: "2026-12-12T10:04:00Z" },
    });
    const { onSaved, onOpenChange, onReload } = await mount();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("docs/refunds.md changed since you opened it. Nothing was saved.");
    expect(alert).toHaveTextContent("Live now: revision 4 by ci-bot (agent)");
    expect(screen.getByLabelText("Title")).toHaveValue("Refund escalation");
    expect(onSaved).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledWith(true);
  });
});
