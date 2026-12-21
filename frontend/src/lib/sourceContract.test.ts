// A rung prints one way on every surface: the dashboard's text and words are held to the
// vectors the server's and the CLI's tests read, sdk/testdata/rung_text_vectors.json.
import { describe, expect, it } from "vitest";
import type { RungView } from "../api/catalog";
import { repositoryText } from "../test/opNames";
import { rungText, rungWords, wordLine } from "./sourceContract";

type Vector = { rung: RungView; text: string; words: string };
// null in a frontend-only checkout, which has no sdk tree.
const vectorText = await repositoryText("sdk", "testdata/rung_text_vectors.json");
const vectors = vectorText === null ? null : (JSON.parse(vectorText) as Vector[]);

describe("rungText and rungWords", () => {
  // Fails when the dashboard prints a rung otherwise than the server and the CLI do.
  it("print every vector's text and words", () => {
    if (vectors === null) return;
    expect(vectors.length).toBeGreaterThan(0);
    for (const { rung, text, words } of vectors) {
      expect(rungText(rung), JSON.stringify(rung)).toBe(text);
      expect(rungWords(rung), JSON.stringify(rung)).toBe(words);
    }
  });

  // Fails when a rung a later server adds prints as anything but its name.
  it("prints an unknown rung as its name", () => {
    const rung = { name: "delegated", days: null, ttl_s: null };
    expect(rungText(rung)).toBe("delegated");
    expect(rungWords(rung)).toBe("delegated");
  });
});

describe("wordLine", () => {
  // Fails when a word's state reads otherwise, or a reason the server did not send shows.
  it("words a capability word's state", () => {
    expect(wordLine({ declared: true, proven: false, proven_at: null, reason: "" })).toBe("declared, not proven");
    expect(wordLine({ declared: false, proven: false, proven_at: null, reason: "" })).toBe("—");
    expect(wordLine({ declared: true, proven: true, proven_at: null, reason: "" })).toBe("proven");
    expect(wordLine({ declared: true, proven: false, proven_at: null, reason: "no_report" })).toBe(
      "declared, not proven (no_report)",
    );
  });
});
