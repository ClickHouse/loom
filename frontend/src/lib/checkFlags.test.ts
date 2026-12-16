import { describe, expect, it } from "vitest";
import type { DecisionCheckFlag } from "../api";
import { flagGroups, flagSpans } from "./checkFlags";

// A flag on the quote marks its own characters; a flag on another field marks the quote's
// same words, since a text the outcome repeats is flagged on the outcome alone. Offsets count
// code points, as the server's do.

const flag = (over: Partial<DecisionCheckFlag>): DecisionCheckFlag => ({
  category: "number",
  text: "18%",
  field: "outcome",
  quote_index: null,
  char_start: 0,
  char_end: 3,
  offset_ms: null,
  said_at: null,
  suggestion: "",
  reviewed: false,
  recording_file: 0,
  offset_text: "",
  ...over,
});

describe("flagSpans", () => {
  it("marks an outcome's flag where the quote holds its words, in any case and spacing", () => {
    const text = "Ben: we ship to  RUSSIA  at 18% now";
    const spans = flagSpans(
      "f",
      [flag({}), flag({ category: "name", text: "Acme Russia" }), flag({ text: "russia" })],
      text,
    );
    expect(spans.map((s) => [s.start, s.end, s.id])).toEqual([
      [17, 23, "f-0"],
      [28, 31, "f-1"],
    ]);
  });

  it("matches whole words only and counts code points", () => {
    const text = "🎉 Ruskin then Rusk";
    const [span] = flagSpans("f", [flag({ category: "term", text: "Rusk" })], text);
    expect([span.start, span.end]).toEqual([14, 18]);
    expect(Array.from(text).slice(span.start, span.end).join("")).toBe("Rusk");
  });

  it("keeps a quote flag's own characters, and another quote's flag marks its words here", () => {
    const own = flag({ field: "quote", quote_index: 0, char_start: 4, char_end: 7 });
    const other = flag({ field: "quote", quote_index: 2, text: "May", category: "name" });
    const spans = flagSpans("f", [own, other], "Pay 18% in May");
    expect(spans.map((s) => [s.start, s.end])).toEqual([
      [4, 7],
      [11, 14],
    ]);
  });
});

describe("flagGroups", () => {
  it("tells texts apart as Python's casefold does", () => {
    const groups = flagGroups([flag({ text: "Straße" }), flag({ category: "term", text: "STRASSE" })]);
    expect(groups).toHaveLength(1);
  });
});
