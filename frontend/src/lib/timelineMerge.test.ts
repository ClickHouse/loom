import { describe, expect, it } from "vitest";
import { timelineStep } from "../test/agentUse";
import { memoryRead } from "../test/session";
import { firstReads, mergeSteps, rowKey, secondOf, sharedSeconds } from "./timelineMerge";

const at = (s: number) => new Date(Date.parse("2026-12-10T10:00:00Z") + s * 1000).toISOString();
const code = (...seconds: number[]) => seconds.map((s) => timelineStep({ ts: at(s) }));
const reads = (...seconds: number[]) => seconds.map((s) => memoryRead({ ts: at(s), request_id: `req-${s}` }));
const names = (...args: Parameters<typeof mergeSteps>) => mergeSteps(...args).map(rowKey);

describe("a session's two lists as one", () => {
  it("memory steps after the last loaded code step wait", () => {
    expect(names(code(1, 5), reads(0, 3, 9), true)).toEqual(["mreq-0", "c0", "mreq-3", "c1"]);
    expect(names(code(1, 5, 12), reads(0, 3, 9), false)).toEqual(["mreq-0", "c0", "mreq-3", "c1", "mreq-9", "c2"]);
    // A list of one kind is that kind, in its order.
    expect(names([], reads(0, 3), false)).toEqual(["mreq-0", "mreq-3"]);
    expect(names(code(1, 5), [], true)).toEqual(["c0", "c1"]);
  });

  it("memory steps on screen before the code steps stay", () => {
    expect(names(code(1, 5), reads(0, 9, 12), true, at(9))).toEqual(["mreq-0", "c0", "c1", "mreq-9"]);
    expect(names(code(1, 5, 10), reads(0, 9, 12), true, at(9))).toEqual(["mreq-0", "c0", "c1", "mreq-9", "c2"]);
  });

  it("is cut before the memory step past the most, counted from a time", () => {
    const rows = mergeSteps(code(1, 5, 7), reads(0, 3, 6, 9), false);
    const cut = (...args: [number, string?]) => firstReads(rows, ...args).map(rowKey);
    expect(cut(2)).toEqual(["mreq-0", "c0", "mreq-3", "c1"]);
    expect(cut(1, at(3))).toEqual(["mreq-0", "c0", "mreq-3", "c1", "mreq-6", "c2"]);
    expect(firstReads(rows, 4)).toBe(rows);
  });

  it("a tie puts the memory step first and marks the second", () => {
    const steps = code(4, 5, 7.25);
    const served = reads(5, 7, 9);
    expect(names(steps, served, false)).toEqual(["c0", "mreq-5", "c1", "mreq-7", "c2", "mreq-9"]);
    expect(sharedSeconds(steps, served)).toEqual(new Set([secondOf(at(5)), secondOf(at(7))]));
  });

  it("names a memory step the same when earlier ones land", () => {
    expect(names([], reads(3), false)).toEqual(["mreq-3"]);
    expect(names([], reads(0, 3), false)).toEqual(["mreq-0", "mreq-3"]);
    // One read a second is answered of those with no request recorded.
    expect(names([], [memoryRead({ ts: at(0), request_id: "" })], false)).toEqual([`m${at(0)}`]);
  });

  it("reads a time with no zone as UTC, beside one that names it", () => {
    const step = timelineStep({ ts: "2026-12-10 10:00:05" });
    expect(sharedSeconds([step], reads(5))).toEqual(new Set([secondOf(at(5))]));
  });
});
