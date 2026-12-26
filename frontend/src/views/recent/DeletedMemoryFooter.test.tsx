import { cleanup, render, renderHook, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeEntry, MemoryListEntry } from "../../api";
import { ApiError } from "../../lib/errors";
import { DeletedMemoryFooter, PRIVACY_LINE, RETIRED_LINE, useDocumentsOfDecisions } from "./DeletedMemoryFooter";

// The line and actions under a deleted memory: a decision deleted for good for privacy
// offers nothing; one retired with a document that can still bring it back offers that
// document's restore first; a row whose text is refused keeps its Restore unavailable, with
// why.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  restoreKnowledge: vi.fn(),
  restoreMemory: vi.fn(async () => ({ restored: true })),
  clearMemoryExpiry: vi.fn(async () => ({ touched: false })),
}));
vi.mock("../../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../../api")>()), ...api }));
const confirm = vi.hoisted(() => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/ConfirmDialog", () => confirm);
const toasts = vi.hoisted(() => ({ toast: vi.fn(), toastError: vi.fn(), toastErrorLine: vi.fn() }));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  ...toasts,
}));

const PLACE = { org: "acme", namespace: "eng", agent: "loom-ui" };

function memory(over: Partial<MemoryListEntry> = {}): MemoryListEntry {
  return {
    memory_key: "decision:rollout",
    memory_id: "m1",
    memory_type: "decision",
    confidence: 1,
    version: 3,
    created_at: "2026-12-01T10:00:00Z",
    expires_at: null,
    tombstoned_at: "2026-12-03T14:12:00Z",
    pinned: false,
    tags: [],
    agent: "loom-decisions",
    source_trace: "decision_cascade:deleted",
    ...over,
  };
}

const DOC = {
  source_uri: "docs/q4.md",
  title: "Q4 review",
  tags: [],
  ingested_at: "2026-11-01T10:00:00Z",
  chunk_count: 0,
  superseded: true,
  decisions_restorable_until: "2026-12-17T14:12:00Z",
  decisions_restorable_ids: ["m1"],
} as KnowledgeEntry;

function footer(entry: MemoryListEntry, docs: Map<string, KnowledgeEntry> | null, onRestored = vi.fn()) {
  render(<DeletedMemoryFooter entry={entry} place={PLACE} restoreReason={null} docs={docs} onRestored={onRestored} />);
  return onRestored;
}

/** What memory.restore answers for a row whose text a delete or an erasure refused. */
const forgotten = () =>
  new ApiError({
    status: 422,
    code: "VALIDATION_FAILED",
    message: "The value is refused by a previous deletion",
    requestId: "rid-7",
    detail: { code: "VALIDATION_FAILED", message: "The value is refused by a previous deletion", reason: "forgotten" },
  });

const REFUSED_REASON = "Its text is refused, so it cannot be restored.";
const REFUSED_LINE = /its text is refused, so it cannot be restored$/;

describe("a deleted decision's footer", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if a repository's trunk, whose review restores nothing, offers a Restore.
  it("on a trunk says when the row was deleted and offers no Restore", () => {
    render(
      <DeletedMemoryFooter
        entry={memory({ source_trace: "" })}
        place={PLACE}
        restoreReason={null}
        restores={false}
        docs={null}
        onRestored={vi.fn()}
      />,
    );
    expect(screen.getByText(/^Deleted/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("offers nothing for a decision deleted for good for privacy", () => {
    footer(memory({ source_trace: "decision_cascade:privacy:retention" }), new Map());
    expect(screen.getByText(PRIVACY_LINE)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("restores the document that brings the decision back", async () => {
    api.restoreKnowledge.mockResolvedValue({
      restored: true,
      reason: "",
      decisions_restored: 3,
      decisions_not_restored: { replaced: 0, expired: 0 },
    });
    const onRestored = footer(memory(), new Map([["m1", DOC]]));
    expect(
      screen.getByText(
        "Retired because its source document Q4 review was deleted. Restoring the document by Dec 17, 2026 brings this decision back with it.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Restore its document…" }));
    expect(confirm.confirmAction).toHaveBeenCalledWith(expect.objectContaining({ confirmLabel: "Restore document" }));
    await waitFor(() =>
      expect(api.restoreKnowledge).toHaveBeenCalledWith({ org: "acme", namespace: "eng" }, "docs/q4.md"),
    );
    await waitFor(() => expect(onRestored).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "Restore this decision only…" })).toBeInTheDocument();
  });

  it("keeps the restore of the decision alone when no document maps", async () => {
    footer(memory(), new Map());
    expect(screen.getByText(RETIRED_LINE)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Restore…" }));
    expect(confirm.confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Restore this decision?" }));
    await waitFor(() => expect(api.restoreMemory).toHaveBeenCalled());
  });

  // Fails when a deleted row promises a restore whatever removed it: a list entry does not
  // say whether memory.delete or memory.clear, which refuse the text, wrote its tombstone.
  it("says the days left to restore only with what stops a restore", () => {
    footer(memory({ memory_key: "notes/a", source_trace: "" }), null);
    expect(screen.getByText(/days? left to restore, unless its text is refused$/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Restore" })).not.toHaveAttribute("aria-disabled");
  });

  // Fails when a row whose trace says its delete refused the text offers a Restore that
  // sends a call, or one that does not say why it is unavailable.
  it("shows Restore unavailable, with why, for a row whose delete refused its text", async () => {
    footer(memory({ memory_key: "notes/a", source_trace: "memory.delete_version:3" }), null);
    expect(screen.getByText(REFUSED_LINE)).toBeInTheDocument();
    expect(screen.queryByText(/left to restore/)).toBeNull();
    const restore = screen.getByRole("button", { name: "Restore" });
    expect(restore).toHaveAttribute("aria-disabled", "true");
    expect(restore).toHaveAccessibleDescription(REFUSED_REASON);
    await userEvent.click(restore);
    expect(api.restoreMemory).not.toHaveBeenCalled();
  });

  // Fails when a row the list says a restore would refuse promises the days left, offers a
  // Restore that sends a call, or says so only after a refused click.
  it("shows Restore unavailable, with why, before any click for a row the list marks as refused", async () => {
    footer(memory({ memory_key: "notes/a", source_trace: "", restore_refused: true }), null);
    expect(screen.getByText(REFUSED_LINE)).toBeInTheDocument();
    expect(screen.queryByText(/left to restore/)).toBeNull();
    const restore = screen.getByRole("button", { name: "Restore" });
    expect(restore).toHaveAttribute("aria-disabled", "true");
    expect(restore).toHaveAccessibleDescription(REFUSED_REASON);
    await userEvent.click(restore);
    expect(api.restoreMemory).not.toHaveBeenCalled();
    expect(toasts.toastErrorLine).not.toHaveBeenCalled();
  });

  // Fails when a retired decision the list marks as refused still offers its document's
  // restore, which leaves a decision whose text is refused deleted.
  it("offers no restore of its document for a retired decision the list marks as refused", () => {
    footer(memory({ restore_refused: true }), new Map([["m1", DOC]]));
    expect(screen.getByText(REFUSED_LINE)).toBeInTheDocument();
    expect(screen.queryByText(/^Retired because/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Restore its document…" })).toBeNull();
    expect(screen.getByRole("button", { name: "Restore…" })).toHaveAccessibleDescription(REFUSED_REASON);
  });

  // Fails when a restore the server refused for a refused text ends in "Restore failed",
  // names a cause the answer does not give (an erasure answers the same), drops the
  // request id, or unmounts the Restore that holds the focus.
  it("says the text is refused when the server refuses the restore, and keeps Restore in place, unavailable", async () => {
    const refusal = forgotten();
    api.restoreMemory.mockRejectedValueOnce(refusal);
    const onRestored = footer(memory({ memory_key: "notes/a", source_trace: "" }), null);
    const restore = screen.getByRole("button", { name: "Restore" });
    await userEvent.click(restore);
    await waitFor(() =>
      expect(toasts.toastErrorLine).toHaveBeenCalledWith("notes/a was not restored: its text is refused.", refusal),
    );
    expect(toasts.toast).not.toHaveBeenCalled();
    expect(toasts.toastError).not.toHaveBeenCalled();
    expect(onRestored).not.toHaveBeenCalled();
    expect(screen.getByText(REFUSED_LINE)).toBeInTheDocument();
    expect(screen.queryByText(/left to restore/)).toBeNull();
    // The button pressed is the one that stays, so the focus never left it.
    expect(screen.getByRole("button", { name: "Restore" })).toBe(restore);
    expect(restore).toHaveFocus();
    expect(restore).toHaveAttribute("aria-disabled", "true");
    expect(restore).toHaveAccessibleDescription(REFUSED_REASON);
    await userEvent.click(restore);
    expect(api.restoreMemory).toHaveBeenCalledTimes(1);
  });

  // Fails when the refusal of an expired row the sweep deleted before the press is lost, or
  // leaves the row saying the days left.
  it("says the text of an expired row is refused when its restore is", async () => {
    const refusal = forgotten();
    api.restoreMemory.mockRejectedValueOnce(refusal);
    const expired = { tombstoned_at: null, expires_at: new Date().toISOString(), expired: true };
    footer(memory({ memory_key: "notes/a", source_trace: "", ...expired }), null);
    expect(screen.getByText("Expired · 14 days left to restore")).toBeInTheDocument();
    const restore = screen.getByRole("button", { name: "Restore" });
    await userEvent.click(restore);
    await waitFor(() => expect(restore).toHaveAccessibleDescription(REFUSED_REASON));
    expect(api.clearMemoryExpiry).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Expired · its text is refused, so it cannot be restored")).toBeInTheDocument();
  });

  // Fails when a retired decision whose restore was refused still offers its document's
  // restore as the way back: the cascade leaves a decision whose text is refused deleted.
  it.each([
    ["with its document", new Map([["m1", DOC]]), "Restore this decision only…"],
    ["with no document read", new Map<string, KnowledgeEntry>(), "Restore…"],
  ])("after a refused restore of a retired decision %s, offers no restore of either", async (_, docs, label) => {
    const refusal = forgotten();
    api.restoreMemory.mockRejectedValueOnce(refusal);
    footer(memory(), docs);
    const restore = screen.getByRole("button", { name: label });
    await userEvent.click(restore);
    expect(confirm.confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Restore this decision?" }));
    await waitFor(() =>
      expect(toasts.toastErrorLine).toHaveBeenCalledWith(
        "decision:rollout was not restored: its text is refused.",
        refusal,
      ),
    );
    expect(screen.getByText(REFUSED_LINE)).toBeInTheDocument();
    expect(screen.queryByText(/^Retired because/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Restore its document…" })).toBeNull();
    // The one button left is the one pressed, so the focus never left it.
    expect(screen.getByRole("button")).toBe(restore);
    expect(restore).toHaveAccessibleName("Restore…");
    expect(restore).toHaveFocus();
    expect(restore).toHaveAttribute("aria-disabled", "true");
    expect(restore).toHaveAccessibleDescription(REFUSED_REASON);
  });

  // Fails when a refusal outlives the tombstone it was about: the list keys a row without
  // its version, so the footer of a key written and removed again is the same one.
  it("judges a key written and removed again anew", async () => {
    api.restoreMemory.mockRejectedValueOnce(forgotten());
    const first = memory({ memory_key: "notes/a", source_trace: "", version: 3, version_text: "3" });
    const props = { place: PLACE, restoreReason: null, docs: null, onRestored: vi.fn() };
    const { rerender } = render(<DeletedMemoryFooter entry={first} {...props} />);
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Restore" })).toHaveAttribute("aria-disabled"));
    rerender(<DeletedMemoryFooter entry={{ ...first, version: 5, version_text: "5" }} {...props} />);
    const restore = screen.getByRole("button", { name: "Restore" });
    expect(restore).not.toHaveAttribute("aria-disabled");
    expect(screen.getByText(/left to restore, unless its text is refused$/)).toBeInTheDocument();
    await userEvent.click(restore);
    await waitFor(() => expect(api.restoreMemory).toHaveBeenCalledTimes(2));
    expect(props.onRestored).toHaveBeenCalledTimes(1);
  });

  it("reports any other failed restore and keeps Restore", async () => {
    const down = new Error("network down");
    api.restoreMemory.mockRejectedValueOnce(down);
    footer(memory({ memory_key: "notes/a", source_trace: "" }), null);
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(toasts.toastError).toHaveBeenCalledWith("Restore failed", down));
    expect(toasts.toastErrorLine).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Restore" })).not.toHaveAttribute("aria-disabled");
  });

  it("reads the deleted documents while the last one read can still bring decisions back", async () => {
    const recent = new Date(Date.now() - 2 * 24 * 3600 * 1000).toISOString();
    const old = new Date(Date.now() - 30 * 24 * 3600 * 1000).toISOString();
    api.listKnowledge
      .mockResolvedValueOnce({ rows: [{ ...DOC, deleted_at: recent }], next_cursor: "c1" })
      .mockResolvedValueOnce({
        rows: [{ ...DOC, source_uri: "b.md", deleted_at: old, decisions_restorable_ids: ["m2"] }],
        next_cursor: "c2",
      });
    const { result } = renderHook(() => useDocumentsOfDecisions("acme", "eng", true, 0));
    await waitFor(() => expect(result.current?.get("m2")?.source_uri).toBe("b.md"));
    expect(api.listKnowledge).toHaveBeenCalledTimes(2);
    expect(api.listKnowledge).toHaveBeenLastCalledWith(
      { org: "acme", namespace: "eng" },
      expect.objectContaining({ deletedOnly: true, limit: 500, cursor: "c1" }),
    );
  });

  // Fails when a decision offers to restore a document past its source's retention, whose
  // restore the next retention pass would delete for good.
  it("maps no decision to a document past its source's retention", async () => {
    api.listKnowledge.mockResolvedValueOnce({
      rows: [{ ...DOC, past_retention: true, retention_days: 30 }],
      next_cursor: null,
    });
    const { result } = renderHook(() => useDocumentsOfDecisions("acme", "eng", true, 0));
    await waitFor(() => expect(result.current).not.toBeNull());
    expect(result.current?.get("m1")).toBeUndefined();
  });
});
