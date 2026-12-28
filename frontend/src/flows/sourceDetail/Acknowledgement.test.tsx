/** A collection-wide source's acknowledgement on the source card, and its admin's Renew. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { confirmAction } from "../../components/ConfirmDialog";
import { MetaList } from "../../components/ui";
import { listTimeTitle } from "../../lib/format";
import type { AccessRule } from "../../lib/knowledgeSources";
import { Acknowledgement, DECLARATION_DUE } from "./Acknowledgement";

vi.mock("../../api/knowledgeSources", () => ({ updateKnowledgeSource: vi.fn() }));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const AT = "2026-12-01T09:30:00Z";
const HASH = "d".repeat(64);
const WIDE: AccessRule = {
  reader_policy: "collection_wide",
  reason: "",
  reader_count: 12,
  acknowledged_at: AT,
  acknowledgement: "ok",
};

function card(rule: AccessRule, admin: boolean, onRenewed = vi.fn()) {
  render(
    <MetaList>
      <Acknowledgement org="acme" namespace="docs" name="handbook" rule={rule} admin={admin} onRenewed={onRenewed} />
    </MetaList>,
  );
  return onRenewed;
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Acknowledgement", () => {
  // Fails when the card names the acknowledgement otherwise than the Library column, or
  // offers Renew to a caller who administers nothing.
  it("names the readers and date, with Renew for an admin alone", () => {
    card(WIDE, false);
    expect(screen.getByText(`Collection-wide · 12 readers · acknowledged ${listTimeTitle(AT)}`)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
    cleanup();
    card({ ...WIDE, acknowledged_at: null }, false);
    expect(screen.queryByText("Acknowledgement")).toBeNull();
    cleanup();
    card({ ...WIDE, reader_policy: "source_permission_checked" }, true);
    expect(screen.queryByText("Acknowledgement")).toBeNull();
  });

  // Fails when a collection-wide source that takes no acknowledgement (a chat source with
  // no private channel, a kind meant for the whole namespace) offers a Renew the server
  // refuses as having nothing to preview.
  it("shows no row for a collection-wide source that takes none", () => {
    card({ ...WIDE, acknowledged_at: null, reader_count: null, acknowledgement: null }, true);
    expect(screen.queryByText("Acknowledgement")).toBeNull();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
  });

  it("says a widened acknowledgement is due, and a missing declaration with no Renew", () => {
    card({ ...WIDE, acknowledgement: "ack_due" }, true);
    expect(
      screen.getByText(`Collection-wide · 12 readers · acknowledged ${listTimeTitle(AT)} · renewal due`),
    ).toBeInTheDocument();
    cleanup();
    card({ ...WIDE, acknowledged_at: null, acknowledgement: "declaration_due" }, true);
    expect(screen.getByText(DECLARATION_DUE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
  });

  // Fails when a source a public grant opens reads as if its count bounded who reads it.
  it("names a public grant in place of the reader count", () => {
    card({ ...WIDE, public_grant: true }, false);
    expect(screen.getByText(`Collection-wide · public grant · acknowledged ${listTimeTitle(AT)}`)).toBeInTheDocument();
  });

  it("renews from a dry run's count and hash, after the confirm", async () => {
    vi.mocked(updateKnowledgeSource).mockImplementation(async (_id, _name, changes) =>
      changes.dry_run ? ({ reader_count: 14, exposure: null, ack_hash: HASH } as never) : ({} as never),
    );
    const onRenewed = card({ ...WIDE, acknowledged_at: null, acknowledgement: "ack_due" }, true);
    expect(screen.getByText("Not acknowledged")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Renew" }));
    await waitFor(() => expect(onRenewed).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateKnowledgeSource).mock.calls.map((c) => c[2])).toEqual([
      { dry_run: true },
      { collection_wide_ack: HASH },
    ]);
    expect(vi.mocked(confirmAction).mock.calls[0]?.[0].message).toContain("14 readers now");
  });

  it("stores nothing when the admin cancels", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ reader_count: 14, exposure: null, ack_hash: HASH } as never);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const onRenewed = card(WIDE, true);
    fireEvent.click(screen.getByRole("button", { name: "Renew" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(updateKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(onRenewed).not.toHaveBeenCalled();
  });
});
