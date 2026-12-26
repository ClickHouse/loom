import { describe, expect, it } from "vitest";
import { MAX_CHARS, wordDiff, type WordRun } from "./wordDiff";

const marks = (runs: WordRun[]) => runs.map((r) => (r.changed ? `[${r.text}]` : r.text)).join("");
const marked = (before: string, after: string) => {
  const diff = wordDiff(before, after);
  return diff && [marks(diff.before), marks(diff.after)];
};

describe("wordDiff", () => {
  // Fails if a changed word is not marked on both sides, or an unchanged one is.
  it("marks the words that differ on each side", () => {
    expect(marked("Deploys freeze on Friday", "Deploys freeze on Thursday")).toEqual([
      "Deploys freeze on [Friday]",
      "Deploys freeze on [Thursday]",
    ]);
    expect(marked("same text", "same text")).toEqual(["same text", "same text"]);
    expect(marked("", "new text")).toEqual(["", "[new text]"]);
  });

  // Fails if a rewritten phrase is cut at each of its spaces.
  it("marks a rewritten phrase as one run", () => {
    expect(marked("keep the old host up", "keep a new one up")).toEqual([
      "keep [the old host] up",
      "keep [a new one] up",
    ]);
  });

  // Fails if the texts lose a line break, which the line diff cuts at.
  it("keeps every line break and space of both texts", () => {
    const [before, after] = ["a  b\n\nc\n", "a b\n\nc d\n"];
    const diff = wordDiff(before, after);
    expect(diff?.before.map((r) => r.text).join("")).toBe(before);
    expect(diff?.after.map((r) => r.text).join("")).toBe(after);
  });

  // Fails if a text past the cap is diffed.
  it("marks nothing past the cap", () => {
    expect(wordDiff("a".repeat(MAX_CHARS), "b")).not.toBeNull();
    expect(wordDiff("a".repeat(MAX_CHARS + 1), "b")).toBeNull();
  });
});
