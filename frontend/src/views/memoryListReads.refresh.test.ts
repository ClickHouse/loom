import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MemoryListResponse } from "../api";
import { act, cleanup, renderHook, waitFor } from "../test/rtl";
import { must } from "../test/must";

// The 8 s refresh of a list whose rows move with no write to the namespace: the two
// instruction-file statuses, a scope that ended and the deleted rows. The server answers
// such a poll with the whole list, under the version it named before, and the rows on
// screen follow the rows it lists.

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

describe.each(LISTS)("the 8 s refresh of %s", (_name, filter, showDeleted) => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(listMemories).mockImplementation(async () => answer(listed));
  });
  afterEach(() => {
    vi.useRealTimers();
    cleanup();
  });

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
});
