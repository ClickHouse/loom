import { describe, expect, it, vi } from "vitest";
import type { NextCall } from "../api/knowledge";
import { ApiError } from "./errors";
import { ROLLOUT_LINE } from "./errorWords";
import type { FileSink } from "./fileSink";
import { EXPIRED_LINE, type ExportPage, pagedDownload, StartAgain } from "./pagedDownload";

/** A sink that keeps each write, and whether it was closed or discarded. */
function memorySink() {
  const writes: string[] = [];
  const state = { closed: false, aborted: false };
  const sink: FileSink = {
    get written() {
      return writes.join("").length;
    },
    write: vi.fn(async (chunk: Uint8Array) => {
      writes.push(new TextDecoder().decode(chunk));
    }),
    close: vi.fn(async () => {
      state.closed = true;
    }),
    abort: vi.fn(async () => {
      state.aborted = true;
    }),
  };
  return { sink, writes, state, text: () => writes.join("") };
}

const next = (cursor: string): NextCall => ({ op: "erasure.export", arguments: { cursor } });
const section = (rows: unknown[], cursor = "") => ({ rows, count: rows.length, next: cursor ? next(cursor) : null });

const FIRST: ExportPage = {
  as_of: "2026-11-02T10:00:00",
  counts: { memory: 1, audit_log: 1 },
  memory: section([{ k: 1 }], "m2"),
  audit_log: section([{ a: 1 }], "a2"),
};
const PAGES: Record<string, ExportPage> = {
  m2: { memory: section([{ k: 2 }], "m3") },
  m3: { memory: section([{ k: 3 }]) },
  a2: { audit_log: section([{ a: 2 }], "a3") },
  a3: { audit_log: section([{ a: 3 }]) },
};

function served(pages = PAGES) {
  const asked: string[] = [];
  const follow = vi.fn(async (call: NextCall) => {
    const cursor = String(call.arguments.cursor);
    asked.push(cursor);
    return pages[cursor];
  });
  return { asked, follow, first: vi.fn(async () => structuredClone(FIRST)) };
}

describe("pagedDownload", () => {
  it("writes four continuations into one file, each section's rows in one array", async () => {
    const { sink, text, state } = memorySink();
    const { asked, follow, first } = served();
    const progress = vi.fn();
    await pagedDownload(first, follow, sink, { onProgress: progress }).run();
    expect(asked).toEqual(["m2", "m3", "a2", "a3"]);
    expect(JSON.parse(text())).toEqual({
      as_of: "2026-11-02T10:00:00",
      memory: [{ k: 1 }, { k: 2 }, { k: 3 }],
      audit_log: [{ a: 1 }, { a: 2 }, { a: 3 }],
      counts: { memory: 3, audit_log: 3 },
    });
    expect(state).toEqual({ closed: true, aborted: false });
    expect(progress).toHaveBeenLastCalledWith({ pages: 5, rows: 6 });
  });

  it("writes each page as it arrives and asks the next only after the write", async () => {
    const { sink, writes } = memorySink();
    const seen: number[] = [];
    const pages = {
      m2: { memory: section([{ k: 2 }], "m3") },
      m3: { memory: section([{ k: 3 }]) },
    };
    const first = async () => ({ as_of: "t", memory: section([{ k: 1 }], "m2") });
    const follow = async (call: NextCall) => {
      seen.push(writes.length);
      return pages[String(call.arguments.cursor) as keyof typeof pages];
    };
    await pagedDownload(first, follow, sink).run();
    // The first page was written before the second was asked, the second before the third.
    expect(seen).toEqual([1, 2]);
    expect(writes).toHaveLength(4);
    expect(JSON.parse(writes.join(""))).toEqual({
      as_of: "t",
      memory: [{ k: 1 }, { k: 2 }, { k: 3 }],
      counts: { memory: 3 },
    });
  });

  it("resumes after a refused page and holds every row once", async () => {
    const { sink, text } = memorySink();
    const { asked, follow, first } = served();
    const refusal = new ApiError({ status: 503, code: "OVERLOADED", message: "busy" });
    let calls = 0;
    const flaky = async (call: NextCall) => {
      calls += 1;
      if (calls === 2) throw refusal;
      return follow(call);
    };
    const download = pagedDownload(first, flaky, sink);
    await expect(download.run()).rejects.toBe(refusal);
    await download.run();
    expect(asked).toEqual(["m2", "m3", "a2", "a3"]);
    const held = JSON.parse(text());
    expect(held.memory).toEqual([{ k: 1 }, { k: 2 }, { k: 3 }]);
    expect(held.counts).toEqual({ memory: 3, audit_log: 3 });
    expect(first).toHaveBeenCalledTimes(1);
  });

  it("discards the file when a resumed page expired, for an export started again", async () => {
    const { sink, state } = memorySink();
    const { follow, first } = served();
    const expiredPage = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      message: "gone",
      detail: { reason: "page_expired" },
    });
    follow.mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", message: "busy" }));
    follow.mockRejectedValueOnce(expiredPage);
    const download = pagedDownload(first, follow, sink);
    await expect(download.run()).rejects.toBeInstanceOf(ApiError);
    expect(state.aborted).toBe(false);
    const stopped = download.run();
    await expect(stopped).rejects.toBeInstanceOf(StartAgain);
    await expect(stopped).rejects.toThrow(EXPIRED_LINE);
    expect(state).toEqual({ closed: false, aborted: true });
    // Start again: a new export from its first page into a new sink.
    const fresh = memorySink();
    await pagedDownload(first, served().follow, fresh.sink).run();
    expect(first).toHaveBeenCalledTimes(2);
    expect(JSON.parse(fresh.text()).counts).toEqual({ memory: 3, audit_log: 3 });
  });

  it("names the cursor of the walk's call before with each continuation", async () => {
    const { sink } = memorySink();
    const { follow, first } = served();
    await pagedDownload(first, follow, sink).run();
    const sent = follow.mock.calls.map(([call]) => call.arguments.last_cursor ?? null);
    expect(sent).toEqual([null, "m2", "m3", "a2"]);
  });

  it("discards the file when an older server's first page cut a section with no next page", async () => {
    const { sink, writes, state } = memorySink();
    const cut = { ...structuredClone(FIRST), audit_log: { rows: [{ a: 1 }], count: 1, truncated: true } };
    const { asked, follow } = served();
    const download = pagedDownload(async () => cut, follow, sink);
    await expect(download.run()).rejects.toThrow(ROLLOUT_LINE);
    // The walk is over: nothing more is asked or written.
    await expect(download.run()).resolves.toBeUndefined();
    expect(asked).toEqual(["m2", "m3"]);
    expect(writes.join("")).not.toContain('"audit_log"');
    expect(state).toEqual({ closed: false, aborted: true });
  });

  it("discards the file when an older server's first page holds no as_of, though it cut nothing", async () => {
    const { sink, writes, state } = memorySink();
    const older: ExportPage = { counts: { memory: 1 }, memory: section([{ k: 1 }]) };
    const { asked, follow } = served();
    await expect(pagedDownload(async () => older, follow, sink).run()).rejects.toThrow(ROLLOUT_LINE);
    expect(asked).toEqual([]);
    expect(writes).toEqual([]);
    expect(state).toEqual({ closed: false, aborted: true });
  });

  it("writes nothing of a page an older server answered without the cursor", async () => {
    const { sink, writes, state } = memorySink();
    const again = { ...structuredClone(FIRST), ignored_args: ["cursor"] };
    const { follow, first } = served({ ...PAGES, m2: again });
    const download = pagedDownload(first, follow, sink);
    await expect(download.run()).rejects.toThrow(ROLLOUT_LINE);
    expect(writes).toHaveLength(1);
    expect(state).toEqual({ closed: false, aborted: true });
  });

  it("cancels the request in flight and discards the file", async () => {
    const { sink, state } = memorySink();
    const controller = new AbortController();
    const { first } = served();
    const follow = (_call: NextCall, signal?: AbortSignal) =>
      new Promise<ExportPage>((_resolve, reject) => {
        signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        controller.abort();
      });
    await expect(pagedDownload(first, follow, sink, { signal: controller.signal }).run()).rejects.toThrow("aborted");
    expect(state).toEqual({ closed: false, aborted: true });
  });

  it("keeps no reference to the rows the first answer held once they are written", async () => {
    const { sink } = memorySink();
    const page = structuredClone(FIRST);
    const { follow } = served();
    await pagedDownload(async () => page, follow, sink).run();
    expect(page.memory).toBeNull();
    expect(page.audit_log).toBeNull();
  });
});
