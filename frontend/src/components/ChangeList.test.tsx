import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, MemoryChange, MemoryChangesResponse } from "../api";
import { useStore } from "../lib/state";
import { ChangeList } from "./ChangeList";

// The change list: the counts of the whole window, one row a key with no text, the
// coverage sentence, and a later page read with the first page's bounds.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, memoryChanges: vi.fn() };
});
import { memoryChanges } from "../api";

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2030-01-01T09:00:00Z",
  namespace: "team",
  complete: true,
  gaps: [],
  summary: "Record time 2030-01-01T09:00:00Z in team: complete.",
};
const CUT: Coverage = {
  ...COVERAGE,
  complete: false,
  gaps: [{ kind: "memory", reason: "cut", count: 1 }],
  summary: "Record time 2030-01-01T09:00:00Z in team: incomplete.",
};

const change = (key: string, more: Partial<MemoryChange> = {}): MemoryChange => ({
  memory_key: key,
  agent: "bot",
  user_id: "-",
  session_id: "-",
  kind: "revised",
  version_before_text: "1893400000000000000",
  version_after_text: "1893488400000000000",
  changed_at: "2029-12-30T10:00:00Z",
  actor: "human:ana",
  source_class: "asserted",
  text_changed: true,
  versions_in_window: 1,
  ...more,
});

const page = (changes: MemoryChange[], more: Partial<MemoryChangesResponse> = {}): MemoryChangesResponse => ({
  since: "2029-12-01T00:00:00Z",
  until: "2030-01-01T09:00:00Z",
  changes,
  counts: { added: 1, revised: 1, retired: 0, deleted: 0, restored: 0 },
  truncated: false,
  next_cursor: null,
  coverage: COVERAGE,
  ...more,
});

describe("ChangeList", () => {
  beforeEach(() => {
    vi.mocked(memoryChanges).mockReset();
    useStore.setState({ identity: { org: "acme", namespace: "team", agent: "dash" } });
  });
  afterEach(cleanup);

  it("shows the counts of the whole window, each key's kind and the coverage sentence", async () => {
    vi.mocked(memoryChanges).mockResolvedValueOnce(
      page([change("deploy/freeze", { kind: "added", version_before_text: null }), change("deploy/window")]),
    );
    render(<ChangeList since="2029-12-01T00:00:00Z" />);
    const list = await screen.findByTestId("change-list");
    expect(vi.mocked(memoryChanges).mock.calls[0]?.[1]).toBe("2029-12-01T00:00:00Z");
    for (const text of ["added 1", "revised 1", "retired 0", "deleted 0", "restored 0", "complete"]) {
      expect(list.textContent).toContain(text);
    }
    expect(screen.getByRole("button", { name: "deploy/freeze" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "deploy/window" })).toBeTruthy();
    expect(screen.getByTestId("change-list-coverage").textContent).toContain(COVERAGE.summary);
    expect(list.textContent).toContain("2029-12-30T10:00:00Z · human:ana");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("reads the next page with the cursor and the bounds as first sent, and keeps the first counts", async () => {
    vi.mocked(memoryChanges)
      .mockResolvedValueOnce(page([change("a")], { truncated: true, next_cursor: "c-2", coverage: CUT }))
      .mockResolvedValueOnce(
        page([change("b")], { counts: { added: 9, revised: 9, retired: 9, deleted: 9, restored: 9 } }),
      );
    render(<ChangeList since="2029-12-01T00:00:00Z" />);
    await screen.findByRole("button", { name: "a" });
    expect(screen.getByTestId("change-list-coverage").textContent).toContain("incomplete");
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "b" });
    expect(vi.mocked(memoryChanges).mock.calls[1]?.[2]).toEqual({ cursor: "c-2" });
    expect(screen.getByRole("button", { name: "a" })).toBeTruthy();
    const list = screen.getByTestId("change-list");
    expect(list.textContent).toContain("added 1");
    expect(list.textContent).not.toContain("added 9");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Load more" })).toBeNull());
    expect(screen.getByTestId("change-list-coverage").textContent).toContain(COVERAGE.summary);
  });

  it("drops a later page that answers after the window changed", async () => {
    let answer: (page: MemoryChangesResponse) => void = () => {};
    vi.mocked(memoryChanges)
      .mockResolvedValueOnce(page([change("old")], { truncated: true, next_cursor: "c-2", coverage: CUT }))
      .mockImplementationOnce(() => new Promise<MemoryChangesResponse>((resolve) => (answer = resolve)))
      .mockResolvedValueOnce(page([change("new")]));
    const view = render(<ChangeList since="2029-12-01T00:00:00Z" />);
    await screen.findByRole("button", { name: "old" });
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    view.rerender(<ChangeList since="2029-12-15T00:00:00Z" />);
    await screen.findByRole("button", { name: "new" });
    answer(page([change("late")]));
    // The late answer is handled on a later turn: wait one before looking.
    await new Promise((turn) => setTimeout(turn, 0));
    expect(screen.queryByRole("button", { name: "late" })).toBeNull();
    expect(screen.queryByRole("button", { name: "old" })).toBeNull();
    expect(screen.getByRole("button", { name: "new" })).toBeTruthy();
  });

  it("says so when the read fails, and when no key changed", async () => {
    vi.mocked(memoryChanges).mockRejectedValueOnce(new Error("boom"));
    const first = render(<ChangeList since="2029-12-01T00:00:00Z" />);
    expect((await screen.findByRole("alert")).textContent).toBeTruthy();
    first.unmount();
    vi.mocked(memoryChanges).mockResolvedValueOnce(
      page([], { counts: { added: 0, revised: 0, retired: 0, deleted: 0, restored: 0 } }),
    );
    render(<ChangeList since="2029-12-02T00:00:00Z" />);
    expect((await screen.findByTestId("change-list")).textContent).toContain("No key changed");
  });
});
