import { describe, expect, it } from "vitest";
import { CITATION_REASON_WORDS, citationReason } from "./citationReasons";

describe("The words for a citation reason", () => {
  // Fails if a reason a later server sends is drawn as nothing or as another reason's
  // words, or a name every object inherits is drawn as a function's source.
  it("answers the code for a reason it does not know", () => {
    expect(citationReason("revision_withdrawn")).toBe("revision_withdrawn");
    expect(citationReason("constructor")).toBe("constructor");
    expect(citationReason("superseded")).toBe(CITATION_REASON_WORDS.superseded);
  });
});
