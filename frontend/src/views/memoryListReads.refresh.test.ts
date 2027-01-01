import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { InstructionRef, MemoryListEntry, MemoryListResponse } from "../api";
import { act, cleanup, renderHook, waitFor } from "../test/rtl";
import { must } from "../test/must";

// The 8 s refresh: the rows on screen follow the rows the answer lists. Most cases run over
// the lists whose rows move with no write to the namespace (the two instruction-file
// statuses, a scope that ended and the deleted rows), which the server answers with the
// whole list under the version it named before; the last ones are the browsed list's and
// a first read's that failed or was refused.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMemories: vi.fn(),
}));
import { ApiError, listMemories } from "../api";
import { type ListFilter, useMemoryListRead } from "./memoryListReads";

const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
const OTHER = { ...identity, namespace: "other" };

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
const ENDED: ListFilter = { tags: [], agent: "", status: "scope_ended" };
const IN_FILE: ListFilter = { tags: [], agent: "", status: "in_file" };

// An ended list's answer that lists no row, with the note. The server sends it in two
// states under one label, each with its own reason, which the page does not read.
const noted = (reason: string): MemoryListResponse => ({
  ...answer([]),
  degraded: [`memory.list: fact_scope_unverified (${reason})`],
});
/** The server could not read which scopes ended: the answer passes. */
const unread = () => noted("ReadTimeout");
/** The server read the ends in a namespace of more scoped lines than it reads, and none of
 *  those ended: the answer is the list. */
const settled = () => noted("over 1000 scoped lines");

const refs = (): InstructionRef[] => [{ repo: "r1", path: "AGENTS.md", state: "present", current: true }];
const inFile = (memory_key: string): MemoryListEntry => ({ ...entry(memory_key), instruction_refs: refs() });
/** The rows with the instruction-file refs the server read for each. */
const withRefs = (rows: string[]): MemoryListResponse => ({ ...answer(rows), entries: rows.map(inFile) });
/** The rows of an answer whose refs read failed: it lists no ref of any row, and says so. */
const refsUnread = (rows: string[]): MemoryListResponse => ({
  ...answer(rows),
  degraded: ["memory.list: instruction_refs_unread (ReadTimeout)"],
});

/** What a case moves under the hook: the filter, the namespace, the count of writes. */
interface Moved {
  filter: ListFilter;
  identity: typeof identity;
  memoriesVersion: number;
}

/** The list under `filter`, which `rerender` reads again as the props it is given say. */
function readAs(filter: ListFilter, showDeleted = false) {
  return renderHook(
    (moved: Moved) =>
      useMemoryListRead({
        ...moved,
        filtered: moved.filter.status !== "live",
        page: 0,
        pageSize: 50,
        showDeleted,
      }),
    { initialProps: { filter, identity, memoriesVersion: 0 } },
  );
}

/** The list under `filter`, live or deleted, for a case that moves nothing under it. */
const read = (filter: ListFilter, showDeleted: boolean) => readAs(filter, showDeleted);

type Read = ReturnType<typeof read>["result"];
const keys = (result: Read) => result.current.entries?.map((e) => e.memory_key);
const refsOf = (result: Read) => result.current.entries?.map((e) => e.instruction_refs);

/** The next 8 s refresh, once it is sent: what it asked with. */
async function sent() {
  const before = vi.mocked(listMemories).mock.calls.length;
  await vi.advanceTimersByTimeAsync(8000);
  await waitFor(() => expect(vi.mocked(listMemories).mock.calls.length).toBe(before + 1));
  return must(vi.mocked(listMemories).mock.calls[before][2], "the refresh's options");
}

/** The next 8 s refresh, once the server answered it. */
async function refresh() {
  // The poll names the version it holds, and the answer is the whole list all the same.
  expect((await sent()).known_version).toBe("7");
}

/** The answers on their way, once the page had them. */
async function landed() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(100);
  });
}

/** A write here, once the server answered the first read it starts. */
async function write(rerender: (moved: Moved) => void, filter: ListFilter) {
  const before = vi.mocked(listMemories).mock.calls.length;
  rerender({ filter, identity, memoriesVersion: 1 });
  await waitFor(() => expect(vi.mocked(listMemories).mock.calls.length).toBe(before + 1));
  await landed();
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

  it("repaints a row the answer lists at another version, and no other", async () => {
    listed = ["a", "b"];
    const { result } = read(filter, showDeleted);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const [a] = must(result.current.entries, "the rows read");
    vi.mocked(listMemories).mockImplementationOnce(async () => ({
      ...answer(listed),
      entries: [entry("a"), { ...entry("b"), version_text: "2", value: "b, written again" }],
    }));
    await refresh();
    await waitFor(() => expect(result.current.entries?.[1].value).toBe("b, written again"));
    // The row at the version on screen keeps its object, so its card does not render again,
    // and a row written again is not one that came.
    expect(result.current.entries?.[0]).toBe(a);
    expect(result.current.newRows.size).toBe(0);
  });

  it("repaints what the answer says of every row when one of them moved", async () => {
    listed = ["a", "b"];
    const { result } = read(filter, showDeleted);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    // A row comes, and the answer says something else of a row at the version on screen.
    vi.mocked(listMemories).mockImplementationOnce(async () => ({
      ...answer(["c", "a", "b"]),
      entries: [entry("c"), { ...entry("a"), status: "conflicted" }, entry("b")],
    }));
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["c", "a", "b"]));
    expect(result.current.entries?.[1].status).toBe("conflicted");
  });

  it("follows another order of the same rows", async () => {
    listed = ["a", "b"];
    const { result } = read(filter, showDeleted);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const [a, b] = must(result.current.entries, "the rows read");
    listed = ["b", "a"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["b", "a"]));
    // The rows moved and none was written: each keeps its object.
    expect(result.current.entries?.[0]).toBe(b);
    expect(result.current.entries?.[1]).toBe(a);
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
  it("keeps the ended rows on screen, and takes one off at the next whole answer", async () => {
    listed = ["a", "b"];
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    vi.mocked(listMemories).mockImplementationOnce(async () => unread());
    await refresh();
    await landed();
    // No word that the rows left: the same array, so the ticks stay too.
    expect(result.current.entries).toBe(painted);
    listed = ["a"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
  });

  it("holds one answer with the note, and paints the same answer at the next refresh", async () => {
    listed = ["a", "b"];
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    // Another session took the last ended rows off the list, in a namespace of more scoped
    // lines than the server reads: it lists no row with the note at every read from here on.
    vi.mocked(listMemories).mockImplementation(async () => settled());
    await refresh();
    await landed();
    expect(result.current.entries).toBe(painted);
    // The answer after the held one is the list: the rows leave with no write made here.
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual([]));
  });

  it("holds an answer with the note again after an answer that listed rows", async () => {
    listed = ["a", "b"];
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => unread());
    await refresh();
    listed = ["a"];
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
    const painted = result.current.entries;
    // The ends read fails at every read from here on.
    vi.mocked(listMemories).mockImplementation(async () => unread());
    await refresh();
    await landed();
    // The answer that listed a row was painted, which ended the hold before it: this answer
    // is held in its turn, and the one after it is painted.
    expect(result.current.entries).toBe(painted);
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual([]));
  });

  it("holds once more at the first read a write starts after a held refresh", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    vi.mocked(listMemories).mockImplementation(async () => settled());
    await refresh();
    await landed();
    expect(result.current.entries).toBe(painted);
    // The bound is per read sequence: the write starts one, whose first answer is held over
    // the same rows.
    await write(rerender, ENDED);
    expect(result.current.entries).toBe(painted);
    expect(result.current.refreshing).toBe(false);
    await sent();
    await waitFor(() => expect(keys(result)).toEqual([]));
  });

  it("sets nothing at the refreshes of an empty list that list no row with the note", async () => {
    vi.mocked(listMemories).mockImplementation(async () => settled());
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual([]));
    const painted = result.current.entries;
    const at = result.current.entriesAt;
    // No row is on the page to keep: no answer is held, so none is painted as the one after
    // a held answer, and the empty list does not render again.
    for (let n = 0; n < 3; n++) {
      await refresh();
      await landed();
      expect(result.current.entries).toBe(painted);
    }
    expect(result.current.entriesAt).toBe(at);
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
    await landed();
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
    vi.mocked(listMemories).mockImplementationOnce(async () => ({ ...settled(), ...answer(["a"]) }));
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

  it("drops an earlier refresh that lands after the answer painted after a held one", async () => {
    listed = ["a", "b"];
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    // A slow refresh, then two the server answers with no row and the note: the first is
    // held and the second takes the rows off the page.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            land = resolve;
          }),
      )
      .mockImplementation(async () => settled());
    await refresh();
    await refresh();
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual([]));
    await act(async () => {
      land(answer(["a", "b"]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // The painted answer was taken: the rows it took off are not put back, marked as rows
    // that came, to leave again two refreshes later.
    expect(keys(result)).toEqual([]);
    expect(result.current.newRows.size).toBe(0);
  });

  it("follows an earlier refresh that lands after an answer with the note over an empty list", async () => {
    vi.mocked(listMemories).mockImplementationOnce(async () => settled());
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual([]));
    // A slow refresh, then one the server answers with no row and the note.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            land = resolve;
          }),
      )
      .mockImplementationOnce(async () => settled());
    await refresh();
    await refresh();
    await landed();
    await act(async () => {
      land(answer(["a"]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // The answer had no row to be held over and took nothing: the earlier refresh says more
    // than the empty list, and its row is painted as one that came.
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
    expect(result.current.newRows.size).toBe(1);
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
    await sent();
    // The page shows the failure and no row: the answer is painted as a first read's.
    await waitFor(() => expect(result.current.loadError).toBeNull());
    expect(keys(result)).toEqual([]);
    expect(result.current.filterRead).toBe(true);
  });

  it("follows an earlier refresh that lands after an answer painted over a failed read", async () => {
    listed = [];
    // The first read fails; then a slow refresh, and one the server answers with no row and
    // the note.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockImplementationOnce(async () => {
        throw new Error("the list was not read");
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            land = resolve;
          }),
      )
      .mockImplementationOnce(async () => unread());
    const { result } = read(ENDED, false);
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    await sent();
    await sent();
    await waitFor(() => expect(result.current.loadError).toBeNull());
    expect(keys(result)).toEqual([]);
    await act(async () => {
      land(answer(["a"]));
      await vi.advanceTimersByTimeAsync(100);
    });
    // The painted answer took nothing either, so the earlier refresh still says what the
    // list holds.
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
  });

  it("paints an empty list at the refresh after a write's first read that failed", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => {
      throw new Error("the list was not read");
    });
    rerender({ filter: ENDED, identity, memoriesVersion: 1 });
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    vi.mocked(listMemories).mockImplementation(async () => unread());
    await sent();
    // The failure took the rows the write's read kept off the page: the answer is painted,
    // not held over it.
    await waitFor(() => expect(result.current.loadError).toBeNull());
    expect(keys(result)).toEqual([]);
  });

  it("keeps the ended rows on screen at the first read a write starts", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    vi.mocked(listMemories).mockImplementationOnce(async () => unread());
    await write(rerender, ENDED);
    // The rows were read for this filter: the same array, and the busy mark is gone.
    expect(result.current.entries).toBe(painted);
    expect([result.current.refreshing, result.current.filterRead]).toEqual([false, true]);
    // The next whole answer is painted as the write's first read: no row is marked as one
    // that came.
    listed = ["c", "a"];
    await sent();
    await waitFor(() => expect(keys(result)).toEqual(["c", "a"]));
    expect(result.current.newRows.size).toBe(0);
  });

  it("paints an empty list at the refresh after a write's first read it held", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    // The write took the last ended rows off the list, in a namespace of more scoped lines
    // than the server reads: it lists no row with the note at every read from here on.
    vi.mocked(listMemories).mockImplementation(async () => settled());
    await write(rerender, ENDED);
    expect(result.current.entries).toBe(painted);
    // The answer after the held one is the list: the rows the write took leave the page.
    await sent();
    await waitFor(() => expect(keys(result)).toEqual([]));
    expect([result.current.refreshing, result.current.filterRead]).toEqual([false, true]);
  });

  it("keeps at a write's first read the rows a refresh painted before the first read landed", async () => {
    // The list's first read never lands, and the 8 s tick paints its rows.
    vi.mocked(listMemories).mockImplementationOnce(() => new Promise(() => {}));
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    expect([result.current.filterRead, result.current.listedIn]).toEqual([false, ""]);
    const painted = result.current.entries;
    vi.mocked(listMemories).mockImplementationOnce(async () => unread());
    await write(rerender, ENDED);
    // The rows are the ended list's, whichever read painted them: the page keeps them and
    // says they were read for this filter, in this namespace.
    expect(result.current.entries).toBe(painted);
    expect([result.current.refreshing, result.current.filterRead]).toEqual([false, true]);
    expect(result.current.listedIn).toBe("dev/team");
  });

  it("keeps the rows a refresh painted when the first read behind it lists no row with the note", async () => {
    // The list's read fails. A write starts a slow first read, and the 8 s tick sends a
    // refresh, which paints the list's rows.
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockImplementationOnce(async () => {
        throw new Error("the list was not read");
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            land = resolve;
          }),
      );
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    rerender({ filter: ENDED, identity, memoriesVersion: 1 });
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const painted = result.current.entries;
    await act(async () => {
      land(unread());
      await vi.advanceTimersByTimeAsync(100);
    });
    // The rows on the page are this list's, painted by this read's own refresh: the first
    // read is held over them, and says what a first read says of the rows on the page, the
    // filter and the namespace they were read for and that no read failed.
    expect(result.current.entries).toBe(painted);
    expect([result.current.filterRead, result.current.listedIn, result.current.loadError]).toEqual([
      true,
      "dev/team",
      null,
    ]);
  });

  it("paints an empty list when the first read of the ended list follows another list's rows", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(IN_FILE);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementation(async () => unread());
    rerender({ filter: ENDED, identity, memoriesVersion: 0 });
    // The rows on screen are not the ended list's.
    await waitFor(() => expect(keys(result)).toEqual([]));
    expect(result.current.filterRead).toBe(true);
  });

  it("paints an empty list when the ended list's first read follows another list's refresh", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    // The in-file list's first read never lands, and the 8 s tick paints its rows.
    vi.mocked(listMemories).mockImplementationOnce(() => new Promise(() => {}));
    listed = ["c", "d"];
    rerender({ filter: IN_FILE, identity, memoriesVersion: 0 });
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(keys(result)).toEqual(["c", "d"]));
    vi.mocked(listMemories).mockImplementation(async () => unread());
    rerender({ filter: ENDED, identity, memoriesVersion: 0 });
    // The last first read to land was the ended list's, and the rows on screen are not.
    await waitFor(() => expect(keys(result)).toEqual([]));
    expect(result.current.filterRead).toBe(true);
  });

  it("paints an empty list when the first read in another namespace lists no row with the note", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementation(async () => unread());
    rerender({ filter: ENDED, identity: OTHER, memoriesVersion: 0 });
    // The rows that were on screen are the other namespace's.
    await waitFor(() => expect(result.current.listedIn).toBe("dev/other"));
    expect(keys(result)).toEqual([]);
  });

  it("paints an empty list when a write's first read follows one that failed", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => {
      throw new Error("the list was not read");
    });
    rerender({ filter: ENDED, identity, memoriesVersion: 1 });
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    vi.mocked(listMemories).mockImplementation(async () => unread());
    rerender({ filter: ENDED, identity, memoriesVersion: 2 });
    // The page shows the failure and no row to keep.
    await waitFor(() => expect(result.current.loadError).toBeNull());
    expect(keys(result)).toEqual([]);
  });

  it("paints an empty list when a write's first read follows a Retry still on its way", async () => {
    listed = ["a", "b"];
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => {
      throw new Error("the list was not read");
    });
    rerender({ filter: ENDED, identity, memoriesVersion: 1 });
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    // The Retry blanks the list while it reads, and its answer never comes.
    vi.mocked(listMemories).mockImplementationOnce(() => new Promise(() => {}));
    act(() => {
      result.current.retry();
    });
    await waitFor(() => expect(result.current.entries).toBeNull());
    vi.mocked(listMemories).mockImplementation(async () => unread());
    rerender({ filter: ENDED, identity, memoriesVersion: 2 });
    // The page shows no row to keep.
    await waitFor(() => expect(keys(result)).toEqual([]));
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

describe("the 8 s refresh of a list whose instruction-file refs the server could not read", () => {
  const LIVE: ListFilter = { tags: [], agent: "", status: "live" };
  const PINNED: ListFilter = { tags: [], agent: "", status: "pinned" };
  const again = { version_text: "2", value: "b, written again" };

  it("keeps the refs each row shows, and paints the refs of the next answer that read them", async () => {
    vi.mocked(listMemories).mockImplementation(async () => withRefs(["a", "b"]));
    const { result } = read(IN_FILE, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const [a] = must(result.current.entries, "the rows read");
    // A row comes and one is written again, in an answer whose refs read failed.
    vi.mocked(listMemories).mockImplementationOnce(async () => ({
      ...refsUnread(["c", "a", "b"]),
      entries: [entry("c"), entry("a"), { ...entry("b"), ...again }],
    }));
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["c", "a", "b"]));
    // Unread refs are not refs that left: a row on the page keeps its own, the one written
    // again beside its new text, and the row that says what it said keeps its object.
    expect(result.current.entries?.[1]).toBe(a);
    expect(result.current.entries?.[2]).toEqual({ ...inFile("b"), ...again });
    expect(result.current.entries?.[0].instruction_refs).toBeUndefined();
    // The next answer read them: the row that came shows its refs, with no row moved. The
    // refresh that brings it names no version, so the server answers with the rows.
    vi.mocked(listMemories).mockImplementation(async () => ({
      ...answer(["c", "a", "b"]),
      entries: [inFile("c"), inFile("a"), { ...inFile("b"), ...again }],
    }));
    expect((await sent()).known_version).toBeUndefined();
    await waitFor(() => expect(result.current.entries?.[0].instruction_refs).toEqual(refs()));
    expect(result.current.entries?.[1]).toBe(a);
  });

  it("asks with no version while the rows' refs are owed, and paints them with no row moved", async () => {
    // A list the server answers by version: to the version of the answer whose refs it
    // could not read it would say "unchanged", with no row, until the namespace's next write.
    vi.mocked(listMemories).mockImplementationOnce(async () => refsUnread(["a", "b"]));
    const { result } = read(PINNED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    expect(refsOf(result)).toEqual([undefined, undefined]);
    vi.mocked(listMemories).mockImplementation(async () => withRefs(["a", "b"]));
    expect((await sent()).known_version).toBeUndefined();
    await waitFor(() => expect(refsOf(result)).toEqual([refs(), refs()]));
    // The refs are read: the next refresh names the version it holds.
    await refresh();
  });

  it("keeps the refs each row shows at the first read a write starts", async () => {
    vi.mocked(listMemories).mockImplementationOnce(async () => withRefs(["a", "b"]));
    const { result, rerender } = readAs(IN_FILE);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    const [a] = must(result.current.entries, "the rows read");
    // The write's first read lists the row written again, and could not read the refs.
    vi.mocked(listMemories).mockImplementationOnce(async () => ({
      ...refsUnread(["a", "b"]),
      entries: [entry("a"), { ...entry("b"), ...again }],
    }));
    await write(rerender, IN_FILE);
    await waitFor(() => expect(result.current.entries?.[1].value).toBe("b, written again"));
    // The rows the read kept on the page keep their refs, as at a refresh.
    expect(result.current.entries?.[0]).toBe(a);
    expect(result.current.entries?.[1]).toEqual({ ...inFile("b"), ...again });
    expect(result.current.refreshing).toBe(false);
  });

  it("keeps the refs each row shows at the answer after a held refresh", async () => {
    vi.mocked(listMemories).mockImplementationOnce(async () => withRefs(["a", "b"]));
    const { result } = read(ENDED, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories)
      .mockImplementationOnce(async () => unread())
      .mockImplementationOnce(async () => refsUnread(["a"]));
    await refresh();
    await refresh();
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
    expect(refsOf(result)).toEqual([refs()]);
  });

  it("keeps the refs each row shows at the answer after a write's first read it held", async () => {
    vi.mocked(listMemories).mockImplementationOnce(async () => withRefs(["a", "b"]));
    const { result, rerender } = readAs(ENDED);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories)
      .mockImplementationOnce(async () => unread())
      .mockImplementationOnce(async () => refsUnread(["a"]));
    await write(rerender, ENDED);
    await sent();
    // The rows on the page are the ones the write's read kept: this read painted none.
    await waitFor(() => expect(keys(result)).toEqual(["a"]));
    expect(refsOf(result)).toEqual([refs()]);
  });

  it("keeps the refs each row shows at an answer with another count of hidden profiles", async () => {
    vi.mocked(listMemories).mockImplementationOnce(async () => withRefs(["a", "b"]));
    const { result } = read(LIVE, false);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => ({ ...refsUnread(["a", "b"]), hiddenProfiles: 1 }));
    await refresh();
    await waitFor(() => expect(result.current.entriesAt.hiddenProfiles).toBe(1));
    expect(refsOf(result)).toEqual([refs(), refs()]);
  });

  it("paints the rows as listed at the refresh after a write's first read that failed", async () => {
    vi.mocked(listMemories).mockImplementationOnce(async () => withRefs(["a", "b"]));
    const { result, rerender } = readAs(IN_FILE);
    await waitFor(() => expect(keys(result)).toEqual(["a", "b"]));
    vi.mocked(listMemories).mockImplementationOnce(async () => {
      throw new Error("the list was not read");
    });
    rerender({ filter: IN_FILE, identity, memoriesVersion: 1 });
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    vi.mocked(listMemories).mockImplementation(async () => refsUnread(["a", "b"]));
    await sent();
    await waitFor(() => expect(result.current.loadError).toBeNull());
    // The failure took the rows off the page: none is there to keep its refs.
    expect(refsOf(result)).toEqual([undefined, undefined]);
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
  it("shows no cut mark of the list read before it", async () => {
    vi.mocked(listMemories).mockImplementation(async () => ({ ...answer(["a", "b"]), truncated: true }));
    const { result, rerender } = readAs({ tags: [], agent: "", status: "in_file" });
    await waitFor(() => expect(result.current.truncated).toBe(true));
    vi.mocked(listMemories).mockImplementation(async () => {
      throw new Error("the list was not read");
    });
    rerender({ filter: { tags: [], agent: "", status: "declined_in_review" }, identity, memoriesVersion: 0 });
    await waitFor(() => expect(result.current.loadError).not.toBeNull());
    // The cut list is off the page with its rows.
    expect(result.current.truncated).toBe(false);
  });
});

describe("a first read of the ended list that a server a release behind refuses", () => {
  it("shows no cut mark of the list read before it", async () => {
    vi.mocked(listMemories).mockImplementation(async () => ({ ...answer(["a", "b"]), truncated: true }));
    const { result, rerender } = readAs({ tags: [], agent: "", status: "in_file" });
    await waitFor(() => expect(result.current.truncated).toBe(true));
    vi.mocked(listMemories).mockImplementation(async () => {
      throw new ApiError({ status: 422, code: "VALIDATION_ERROR", message: "applies: unknown value" });
    });
    rerender({ filter: { tags: [], agent: "", status: "scope_ended" }, identity, memoriesVersion: 0 });
    await waitFor(() => expect(result.current.filterRead).toBe(true));
    // An empty list and no failure: the cut list is off the page with its rows.
    expect([keys(result), result.current.loadError]).toEqual([[], null]);
    expect(result.current.truncated).toBe(false);
  });
});
