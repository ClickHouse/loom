import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { removeLiveSource, type LiveRemoveAnswer, type LiveSourceRow } from "../../api/live";
import { REMOVED } from "../../lib/liveSources";
import { liveRow } from "../../test/liveRows";
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import { LiveRemoveDialog } from "./LiveRemoveDialog";

vi.mock("../../api/live", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/live")>()),
  removeLiveSource: vi.fn(),
}));

const remove = vi.mocked(removeLiveSource);
const ID = { org: "acme", namespace: "team" };
const SUMMARY = "Removes events, its stored credential and its 3 operations. Its cards are retired from search.";

// A dry run of a source that stands: `removed` says what an applied remove would do.
const answer = (over: Partial<LiveRemoveAnswer> = {}): LiveRemoveAnswer => ({
  removed: true,
  dry_run: true,
  name: "events",
  operations: 3,
  cards_retired: 2,
  cards_kept: 0,
  summary: SUMMARY,
  ...over,
});

function dialog(reload = vi.fn(async (): Promise<LiveSourceRow[] | null> => [])) {
  render(<LiveRemoveDialog id={ID} row={liveRow()} reload={reload} onClose={vi.fn()} />);
  return reload;
}

beforeEach(() => {
  remove.mockReset();
});
afterEach(() => cleanup());

describe("removing a live source", () => {
  // Fails when the dry run's sentence is reworded, Remove is offered before the exact name
  // is typed, or the removal is not sent as applied.
  it("shows the dry run's summary and removes once the name is typed", async () => {
    remove.mockResolvedValueOnce(answer());
    remove.mockResolvedValueOnce(answer({ removed: true, dry_run: false, summary: "Removed events." }));
    dialog();
    expect(await screen.findByText(SUMMARY)).toBeInTheDocument();
    expect(remove.mock.calls[0].slice(0, 3)).toEqual([ID, "events", false]);
    const button = screen.getByRole("button", { name: "Remove" });
    expect(button).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Type events to confirm"), "event");
    expect(button).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Type events to confirm"), "s");
    expect(button).toBeEnabled();
    await userEvent.click(button);
    expect(await screen.findByText("Removed events.")).toBeInTheDocument();
    expect(remove.mock.calls[1].slice(0, 3)).toEqual([ID, "events", true]);
  });

  // Fails when a source another admin removed since the list was read is still offered
  // for removal, which the server would answer with the same sentence.
  it("shows a dry run that finds no source with Close alone", async () => {
    const gone = "No live source named events in team; nothing was removed.";
    remove.mockResolvedValueOnce(answer({ removed: false, operations: 0, cards_retired: 0, summary: gone }));
    dialog();
    expect(await screen.findByText(gone)).toBeInTheDocument();
    expect(screen.queryByLabelText("Type events to confirm")).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
    // The footer's Close, beside the frame's own close button; no Cancel.
    expect(screen.getAllByRole("button", { name: "Close" }).map((b) => b.textContent)).toContain("Close");
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    expect(remove).toHaveBeenCalledTimes(1);
  });

  // Fails when a removal the server finished reads as a failure because its answer was lost.
  it("reads the list again when the answer is lost, and says Removed when the row is gone", async () => {
    remove.mockResolvedValueOnce(answer());
    remove.mockRejectedValueOnce(new DOMException("aborted", "AbortError"));
    const reload = dialog(vi.fn(async () => []));
    await screen.findByText(SUMMARY);
    await userEvent.type(screen.getByLabelText("Type events to confirm"), "events");
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(await screen.findByText(REMOVED)).toBeInTheDocument();
    expect(reload).toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says why a lost removal is unknown while the row remains", async () => {
    remove.mockResolvedValueOnce(answer());
    remove.mockRejectedValueOnce(new DOMException("aborted", "AbortError"));
    dialog(vi.fn(async () => [liveRow()]));
    await screen.findByText(SUMMARY);
    await userEvent.type(screen.getByLabelText("Type events to confirm"), "events");
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
    expect(screen.queryByText(REMOVED)).toBeNull();
  });
});
