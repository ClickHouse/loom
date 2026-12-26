import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  confirmLiveCatalogue,
  type LiveCatalogueConfirmAnswer,
  type LiveCatalogueState,
  type LiveSourceRow,
} from "../../api/live";
import { ApiError } from "../../lib/errors";
import { liveRow } from "../../test/liveRows";
import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { ALREADY_CONFIRMED, CatalogueHeldDialog, CONFIRMED, PREVIEW_CHANGED } from "./CatalogueHeldDialog";

vi.mock("../../api/live", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/live")>()),
  confirmLiveCatalogue: vi.fn(),
}));

const confirm = vi.mocked(confirmLiveCatalogue);
const ID = { org: "acme", namespace: "team" };
const HELD = { source: "directory", operation: "accounts", partition: "eu" };
const HASH = "ab".repeat(32);

const preview = (over: Partial<LiveCatalogueConfirmAnswer> = {}): LiveCatalogueConfirmAnswer => ({
  source_name: "directory",
  operation: "accounts",
  partition: "eu",
  accepted_rows: 100,
  proposed_rows: 30,
  would_retire: 70,
  preview_sha256: HASH,
  confirmed: false,
  refresh_requested: false,
  ...over,
});

const refusal = (reason: string, detail: Record<string, unknown> = {}) =>
  new ApiError({
    status: 409,
    code: "PRECONDITION_FAILED",
    message: `refused: ${reason}`,
    detail: { reason, ...detail },
  });

function dialog(held = HELD, rows: LiveSourceRow[] | null = []) {
  const reload = vi.fn(async (): Promise<LiveSourceRow[] | null> => rows);
  const onClose = vi.fn();
  render(<CatalogueHeldDialog id={ID} held={held} reload={reload} onClose={onClose} />);
  return { reload, onClose };
}

beforeEach(() => {
  confirm.mockReset();
});
afterEach(() => cleanup());

describe("confirming a held catalogue partition", () => {
  // Fails when the dry run is not asked for first, its counts are not shown, or Confirm does
  // not send the hash that dry run answered.
  it("shows the dry run's counts and confirms with its hash", async () => {
    confirm.mockResolvedValueOnce(preview());
    confirm.mockResolvedValueOnce(preview({ confirmed: true, refresh_requested: true }));
    const { reload, onClose } = dialog();
    expect(await screen.findByText("about 70 records")).toBeInTheDocument();
    const form = screen.getByRole("form", { name: "Confirm held partition" });
    expect(form).toHaveTextContent("100");
    expect(form).toHaveTextContent("30");
    expect(confirm.mock.calls[0].slice(0, 5)).toEqual([ID, "directory", "accounts", "eu", ""]);
    await userEvent.click(within(form).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(CONFIRMED));
    expect(confirm.mock.calls[1].slice(0, 5)).toEqual([ID, "directory", "accounts", "eu", HASH]);
    expect(reload).toHaveBeenCalled();
  });

  // Fails when a changed preview closes the dialog, keeps the old counts, or is confirmed
  // again with the old hash.
  it("shows a changed preview's new counts and confirms with the new hash", async () => {
    const fresh = { accepted_rows: 100, proposed_rows: 20, would_retire: 80, preview_sha256: "cd".repeat(32) };
    confirm.mockResolvedValueOnce(preview());
    confirm.mockRejectedValueOnce(refusal("preview_changed", { preview: fresh }));
    confirm.mockResolvedValueOnce(preview({ ...fresh, confirmed: true, refresh_requested: true }));
    const { reload, onClose } = dialog();
    await screen.findByText("about 70 records");
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText(PREVIEW_CHANGED)).toBeInTheDocument();
    expect(screen.getByText("about 80 records")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(reload).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(CONFIRMED));
    expect(confirm.mock.calls[2][4]).toBe("cd".repeat(32));
  });

  // Fails when a second click, or another admin's confirmation, reads as a failure.
  it("closes with Already confirmed when the partition is no longer held", async () => {
    confirm.mockResolvedValueOnce(preview());
    confirm.mockRejectedValueOnce(refusal("not_held"));
    const { reload, onClose } = dialog();
    await screen.findByText("about 70 records");
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(ALREADY_CONFIRMED));
    expect(reload).toHaveBeenCalled();
  });

  it("closes with Already confirmed when the dry run finds the partition no longer held", async () => {
    confirm.mockRejectedValueOnce(refusal("not_held"));
    const { reload, onClose } = dialog();
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(ALREADY_CONFIRMED));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  /** The source's row read again, its catalogue holding the partition or no longer. */
  const reread = (held: boolean): LiveSourceRow[] => {
    const at = "2026-12-01T10:00:00Z";
    const hold = { accepted: 100, proposed: 30, first_held_at: at, agreeing_runs: 0 };
    const card: LiveCatalogueState = {
      operation: "accounts",
      entity_kind: "account",
      state: held ? "held" : "fresh",
      rows: 100,
      last_accepted_at: at,
      last_run_at: at,
      failures: 0,
      partitions: [{ name: "eu", rows: 100, accepted_at: at, held: held ? hold : null }],
      last_error: "",
      last_error_text: "",
      dropped: {},
      columns: null,
      partition_column: "region",
    };
    return [liveRow({ name: "directory", catalogues: [card] })];
  };

  // Fails when a confirmation the server may have taken reads as done although the source
  // read again still holds the partition, failed, or no longer shows the catalogue.
  it.each([
    ["the partition is no longer held", reread(false), CONFIRMED],
    ["the partition is still held", reread(true), null],
    ["the read failed", null, null],
    ["the source is gone", [], null],
    ["the catalogue is gone", [liveRow({ name: "directory", catalogues: [] })], null],
  ])("an unanswered Confirm reads the card again: %s", async (_case, rows, closed) => {
    confirm.mockResolvedValueOnce(preview());
    confirm.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const { reload, onClose } = dialog(HELD, rows);
    await screen.findByText("about 70 records");
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    if (closed) await waitFor(() => expect(onClose).toHaveBeenCalledWith(closed));
    else {
      expect(await screen.findByRole("alert")).toBeInTheDocument();
      expect(onClose).not.toHaveBeenCalled();
    }
  });

  // Fails when a catalogue of one partition is named by an empty string in the dialog.
  it("names a catalogue's one partition", async () => {
    confirm.mockResolvedValueOnce(preview({ partition: "" }));
    dialog({ ...HELD, partition: "" });
    expect(await screen.findByText("directory · accounts · one partition")).toBeInTheDocument();
    expect(confirm.mock.calls[0][3]).toBe("");
  });

  it("shows another refusal and offers Retry for a failed dry run", async () => {
    confirm.mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", message: "retry shortly" }));
    confirm.mockResolvedValueOnce(preview());
    dialog();
    expect(await screen.findByRole("alert")).toHaveTextContent("retry shortly");
    expect(screen.getByRole("button", { name: "Confirm" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("about 70 records")).toBeInTheDocument();
  });
});
