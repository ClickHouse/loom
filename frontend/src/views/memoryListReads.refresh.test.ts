import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MemoryListResponse } from "../api";
import { act, cleanup, renderHook, waitFor } from "../test/rtl";
import { must } from "../test/must";

// The 8 s refresh: the rows on screen follow the rows the answer lists. Most cases run over
// the lists whose rows move with no write to the namespace (the two instruction-file
// statuses, a scope that ended and the deleted rows), which the server answers with the
// whole list under the version it named before; the last ones are the browsed list's and
// a first read's that failed.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMemories: vi.fn(),
}));
import { listMemories } from "../api";
import { type ListFilter, useMemoryListRead } from "./memoryListReads";

const identity = { org: "dev", namespace: "team", agent: "loom-ui" };

const entry = (memory_key: string): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  version_text: "1",
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "bot",
  user_id: "u",
  session_id: "s",
  value: `value of ${memory_key}`,
});

// What the server lists at the next read: new rows each time, as a parsed answer's are.
let listed: string[] = [];

const answer = (rows: string[]): MemoryListResponse => ({
  entries: rows.map(entry),
  total: rows.length,
  today: 0,
  truncated: false,
  namespace_version: "7",
});

const LISTS: Array<[string, ListFilter, boolean]> = [
  ["In an instruction file", { tags: [], agent: "", status: "in_file" }, false],
  ["Declined in review", { tags: [], agent: "", status: "declined_in_review" }, false],
  ["Applies to: ended", { tags: [], agent: "", status: "scope_ended" }, false],
  ["Recently deleted", { tags: [], agent: "", status: "live" }, true],
];

function read(filter: ListFilter, showDeleted: boolean) {
  return renderHook(() =>
    useMemoryListRead({
      identity,
      filter,
      filtered: filter.status !== "live",
      page: 0,
      pageSize: 50,
      showDeleted,
      memoriesVersion: 0,
    }),
  );
}

type Read = ReturnType<typeof read>["result"];
const keys = (result: Read) => result.current.entries?.map((e) => e.memory_key);

/** The next 8 s refresh, once the server answered it. */
async function refresh() {
  const before = vi.mocked(listMemories).mock.calls.length;
  await vi.advanceTimersByTimeAsync(8000);
  await waitFor(() => expect(vi.mocked(listMemories).mock.calls.length).toBe(before + 1));
  // The poll names the version it holds, and the answer is the whole list all the same.
  expect(must(vi.mocked(listMemories).mock.calls[before][2], "the refresh's options").known_version).toBe("7");
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.mocked(listMemories).mockImplementation(async () => answer(listed));
});
afterEach(() => {
  vi.useRealTimers();
  cleanup();
});

describe.each(LISTS)("the 8 s refresh of %s", (_name, filter, showDeleted) => {
  it("takes a row the list dropped off the screen when no row came", async () => {
    listed = ["a", "b"];
    const { result } = read(filter, showDeleted);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    listed = ["a"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
    expect(result.current.newRows.size).toBe(0);
    // The last row leaves too: the list is empty, not held at its last answer.
    listed = [];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual([]));
  });

  it("paints a row that comes back alone after it left", async () => {
    listed = ["a", "b"];
    const { result } = read(filter, showDeleted);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    listed = ["c", "a"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["c", "a"]));
    listed = ["c", "a", "b"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["c", "a", "b"]));
    // It is marked as the row that came, and no other is.
    expect([...result.current.newRows].map((id) => JSON.parse(id).at(-1))).toEqual(["b"]);
  });

  it("keeps the rows on screen as they are when the list holds the same rows", async () => {
    listed = ["a", "b"];
    const { result } = read(filter, showDeleted);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    const at = result.current.entriesAt;
    await refresh();
    await refresh();
    // The same array: no card renders again, and a tick, the focus and the scroll stay.
    expect(result.current.entries).toBe(painted);
    expect(result.current.entriesAt).toBe(at);
    expect(result.current.newRows.size).toBe(0);
  });

  it("drops a refresh's answer that lands after a later refresh's", async () => {
    listed = ["a", "b"];
    const { result } = read(filter, showDeleted);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    // A slow refresh: the server read the list while it still held both rows.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          land = resolve;
        }),
    );
    await refresh();
    listed = ["a"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
    await act(async () => {
      land(answer(["a", "b"]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // The row that left is not put back, to leave again at the next refresh.
    expect(keys(result)).toEqual(["a"]);
    expect(result.current.newRows.size).toBe(0);
  });

  it("paints a first read that lands after a refresh sent behind it", async () => {
    // A slow first read: the 8 s tick sends a refresh while it is on its way.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          land = resolve;
        }),
    );
    listed = ["a"];
    const { result } = read(filter, showDeleted);
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
    expect(result.current.filterRead).toBe(false);
    await act(async () => {
      land(answer(["a", "b"]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // A refresh does not say which filter its rows were read for, so the first read is not
    // dropped.
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    expect(result.current.filterRead).toBe(true);
  });
});

describe("the 8 s refresh of a list the server could not read whole", () => {
  const ENDED: ListFilter = { tags: [], agent: "", status: "scope_ended" };
  const IN_FILE: ListFilter = { tags: [], agent: "", status: "in_file" };
  // What the server answers when it could not read which scopes ended: no row, and the note.
  const unread = (): MemoryListResponse => ({
    ...answer([]),
    degraded: ["memory.list: fact_scope_unverified (ReadTimeout)"],
  });

  it("keeps the ended rows on screen, and takes one off at the next whole answer", async () => {
    listed = ["a", "b"];
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    vi.mocked(listMemories).mockImplementationOnce(async () => unread());
    await refresh();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    // No word that the rows left: the same array, so the ticks stay too.
    expect(result.current.entries).toBe(painted);
    listed = ["a"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
  });

  it("keeps the reader's notes and the list's figures beside the ended rows", async () => {
    // A whole answer: more matches than the page reads, and one note of the reader's own.
    const whole = (): MemoryListResponse => ({
      ...answer(["a", "b"]),
      total: 1200,
      truncated: true,
      private_entries: [entry("mine")],
      private_total: 1,
      private_namespace: "home",
    });
    vi.mocked(listMemories).mockImplementation(async () => whole());
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    expect([result.current.serverMatches, result.current.notes.total]).toEqual([1200, 1]);
    vi.mocked(listMemories).mockImplementationOnce(async () => unread());
    await refresh();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    // An answer that lists nothing says nothing of the count or of the notes either.
    expect([result.current.truncated, result.current.serverMatches]).toEqual([true, 1200]);
    expect(result.current.notes.rows.map((e) => e.memory_key)).toEqual(["mine"]);
  });

  it("follows an ended list's answer that carries the note and lists rows", async () => {
    // A namespace over the scoped lines the server reads has the note on every answer, with
    // the rows it found: the page shows the rows the server lists.
    listed = ["a", "b"];
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => ({ ...unread(), ...answer(["a"]) }));
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
  });

  it("follows an earlier refresh that lands after an answer it held", async () => {
    listed = ["a", "b"];
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    // A slow refresh, then one the server answers with no row and the note.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            land = resolve;
          }),
      )
      .mockImplementationOnce(async () => unread());
    await refresh();
    await refresh();
    await act(async () => {
      land(answer(["a"]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // The held answer took nothing, so the earlier refresh still says what the list holds.
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
  });

  it("paints an empty list when the first read lists no row with the note", async () => {
    vi.mocked(listMemories).mockImplementation(async () => unread());
    const { result } = read(ENDED, false);
    // The page shows no row to keep.
    await waitFor(() => expect(keys(result)).toEqual([]));
  });

  it("paints an empty list at the refresh after a read that failed", async () => {
    vi.mocked(listMemories).mockImplementationOnce(async () => {
      throw new Error("the list was not read");
    });
    const { result } = read(ENDED, false);
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    vi.mocked(listMemories).mockImplementation(async () => unread());
    const before = vi.mocked(listMemories).mock.calls.length;
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(vi.mocked(listMemories).mock.calls.length).toBe(before + 1));
    // The page shows the failure and no row: the answer is painted as a first read's.
    await waitFor(() => expect(result.current.loadError).toBeNull());
    expect(keys(result)).toEqual([]);
  });

  it("follows the answer of another list that carries the note", async () => {
    // Elsewhere the note says the rows' ends are unread, not that rows are missing.
    listed = ["a", "b"];
    const { result } = read(IN_FILE, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => ({ ...unread(), ...answer(["a"]) }));
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
  });
});

describe("the 8 s refresh of the browsed list", () => {
  const LIVE: ListFilter = { tags: [], agent: "", status: "live" };

  it("takes an earlier refresh when a later one answered and then failed", async () => {
    listed = ["a", "b"];
    const { result } = read(LIVE, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    // A slow refresh, then one whose page is cut where the caller holds notes: it reads the
    // row after the page, and that read fails, so it paints nothing.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            land = resolve;
          }),
      )
      .mockImplementationOnce(async () => ({ ...answer(["a", "b"]), truncated: true, private_total: 1 }))
      .mockImplementationOnce(async () => {
        throw new Error("the row after the page was not read");
      });
    await refresh();
    const before = vi.mocked(listMemories).mock.calls.length;
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(vi.mocked(listMemories).mock.calls.length).toBe(before + 2));
    await act(async () => {
      land(answer(["a", "b", "c"]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // The later refresh was never taken, so the earlier one still says what the list holds.
    await waitFor(() => expect(keys(result)).toEqual(["a", "b", "c"]));
  });

  it("shows the total of the refresh whose rows it shows", async () => {
    listed = ["a", "b"];
    const { result } = read(LIVE, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    // A slow refresh, then one whose page is cut where the caller holds notes: it reads the
    // row after the page, and the slow one answers while that read is on its way.
    let land: (r: MemoryListResponse) => void = () => {};
    let after: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            land = resolve;
          }),
      )
      .mockImplementationOnce(async () => ({
        ...answer(["a", "b", "c"]),
        total: 9,
        truncated: true,
        private_total: 1,
      }))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            after = resolve;
          }),
      );
    await refresh();
    const before = vi.mocked(listMemories).mock.calls.length;
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(vi.mocked(listMemories).mock.calls.length).toBe(before + 2));
    await act(async () => {
      land({ ...answer(["a", "b"]), total: 5 });
      await vi.advanceTimersByTimeAsync(100);
    });
    await act(async () => {
      after(answer([]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // The later refresh is taken last: the page has its rows and its total.
    await waitFor(() => expect(keys(result)).toEqual(["a", "b", "c"]));
    expect(result.current.browsedTotal).toBe(9);
  });
});

describe("a first read that failed", () => {
  it("shows no figure of the list read before it", async () => {
    const props = (filter: ListFilter) => ({
      identity,
      filter,
      filtered: true,
      page: 0,
      pageSize: 50,
      showDeleted: false,
      memoriesVersion: 0,
    });
    vi.mocked(listMemories).mockImplementation(async () => ({ ...answer(["a", "b"]), truncated: true }));
    const { result, rerender } = renderHook((filter: ListFilter) => useMemoryListRead(props(filter)), {
      initialProps: { tags: [], agent: "", status: "in_file" },
    });
    await waitFor(() => expect(result.current.truncated).toBe(true));
    vi.mocked(listMemories).mockImplementation(async () => {
      throw new Error("the list was not read");
    });
    rerender({ tags: [], agent: "", status: "declined_in_review" });
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    // The cut list is off the page with its rows.
    expect(result.current.truncated).toBe(false);
  });
});
