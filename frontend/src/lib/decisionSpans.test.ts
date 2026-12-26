import { describe, expect, it } from "vitest";
import {
  changedPointers,
  codePointSpan,
  codePoints,
  decisionRef,
  labelProblems,
  linesByRow,
  paragraphs,
} from "./decisionSpans";

// A label's spans count code points, as the server's turns do; a text area's selection
// counts UTF-16 units. These fail if an emoji before a selection shifts the span, if a
// paragraph's start is counted in UTF-16 units, if a refusal's line lands on the wrong
// decision row, if a pointer to a changed document is not marked on the row that holds it,
// or if a draft the label's shape refuses is let through to the server.

describe("codePointSpan", () => {
  it("counts a selection after an emoji in code points", () => {
    const text = "🎉 Ship on Friday";
    const from = text.indexOf("Ship");
    // The emoji is two UTF-16 units and one code point.
    expect(from).toBe(3);
    expect(codePointSpan(text, from, from + 4)).toEqual({ start: 2, end: 6 });
  });

  it("counts an emoji inside the selection once", () => {
    const text = "We 👍 agreed";
    expect(codePointSpan(text, 0, text.length)).toEqual({ start: 0, end: codePoints(text) });
    expect(codePoints(text)).toBe(text.length - 1);
  });

  it("adds the paragraph's start and orders a backward selection", () => {
    expect(codePointSpan("abc def", 7, 4, 10)).toEqual({ start: 14, end: 17 });
  });
});

describe("paragraphs", () => {
  it("splits at blank lines with each paragraph's code-point start", () => {
    const text = "First 🎉 line\n\n  \nSecond\n\nThird";
    const parts = paragraphs(text);
    expect(parts.map((p) => p.text)).toEqual(["First 🎉 line", "Second", "Third"]);
    for (const p of parts)
      expect(
        Array.from(text)
          .slice(p.start, p.start + codePoints(p.text))
          .join(""),
      ).toBe(p.text);
  });

  it("keeps a text with no blank line whole and leaves out white space alone", () => {
    expect(paragraphs("one\ntwo")).toEqual([{ text: "one\ntwo", start: 0 }]);
    expect(paragraphs("  \n\n ")).toEqual([]);
  });
});

describe("linesByRow", () => {
  it("puts each gold line on its row and words it by the row", () => {
    const { byRow, other } = linesByRow(
      [
        "gold d2: characters 40-90 are outside turn 7",
        "decisions[0].same_as[0]: no item i-9 in this set",
        "gold d5: unknown",
        "too many decisions",
      ],
      3,
    );
    expect(byRow.get(1)).toEqual(["Decision 2: characters 40-90 are outside turn 7"]);
    expect(byRow.get(0)).toEqual(["Decision 1: same_as[0]: no item i-9 in this set"]);
    expect(other).toEqual(["gold d5: unknown", "too many decisions"]);
  });

  it("names rows d1 to dn", () => {
    expect([0, 1, 9].map(decisionRef)).toEqual(["d1", "d2", "d10"]);
  });
});

describe("labelProblems", () => {
  const row = (support: number, sameAs = 0) => ({
    support: Array.from({ length: support }),
    sameAs: Array.from({ length: sameAs }),
  });

  it("lets a draft that fits through", () => {
    expect(labelProblems([])).toBeNull();
    expect(labelProblems([row(1), row(8, 8)])).toBeNull();
  });

  it("puts each break of the shape on its row, and too many decisions above the rows", () => {
    const problems = labelProblems([row(1), row(0), row(9, 9), ...Array.from({ length: 48 }, () => row(1))]);
    expect(problems?.byRow).toEqual(
      new Map([
        [1, ["Decision 2: mark where the document states it."]],
        [
          2,
          [
            "Decision 3: at most 8 places where the document states it.",
            "Decision 3: at most 8 places in other documents.",
          ],
        ],
      ]),
    );
    expect(problems?.other).toEqual(["A label holds at most 50 decisions."]);
  });
});

describe("changedPointers", () => {
  const pointing = (...items: string[]) => ({ sameAs: items.map((item_id) => ({ item_id })) });
  const name = (itemId: string) => `doc://${itemId}`;

  it("puts each changed document on every row that points to it, and one no row names above the rows", () => {
    const { byRow, other } = changedPointers(
      [pointing("i-2"), pointing(), pointing("i-3", "i-2")],
      ["i-2", "i-4"],
      name,
    );
    expect(byRow).toEqual(
      new Map([
        [0, ["Decision 1: doc://i-2 changed after it was labelled; point to another document of the set."]],
        [2, ["Decision 3: doc://i-2 changed after it was labelled; point to another document of the set."]],
      ]),
    );
    expect(other).toEqual(["doc://i-4 changed after it was labelled; point to another document of the set."]);
  });
});
