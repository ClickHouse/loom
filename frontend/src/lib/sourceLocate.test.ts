import { describe, expect, it } from "vitest";
import {
  entriesOf,
  holderLine,
  LOCATE_STATE_WORDS,
  locateReasonWords,
  matchLine,
  NOT_ADMITTED,
  stateWords,
  type LocateMatch,
} from "./sourceLocate";

const MATCH: LocateMatch = {
  source: "handbook",
  kind: "notion",
  state: "indexed",
  address: "notion:page:1",
  reason: "",
  rule_id: "",
  holders: [],
  listing_state: "",
  seen_at: "",
};

describe("sourceLocate", () => {
  it("words every state and shows an unknown one as itself", () => {
    for (const [state, words] of Object.entries(LOCATE_STATE_WORDS)) expect(stateWords(state)).toBe(words);
    expect(stateWords("later_state")).toBe("later_state");
  });

  it("words a person erasure, a missing listing row, a withheld copy and an unread reason", () => {
    expect(locateReasonWords("person")).toBe("kept out by a person erasure");
    expect(locateReasonWords("not_listed")).toBe("no listing recorded it");
    expect(locateReasonWords("unverified_copy")).toBe("no worker verified its source in time");
    expect(locateReasonWords("stale_copy")).toBe("older than its source allows, due for deletion");
    expect(locateReasonWords("deletion")).toBe("its source's deletion clock is past its bound");
    expect(locateReasonWords("too_large")).toBe("too large");
    expect(locateReasonWords("")).toBe("");
  });

  it("lines a match as its state and reason, and one not admitted as its source alone", () => {
    expect(matchLine(MATCH)).toBe("Indexed");
    // The reason's words repeat the state's: they show once.
    expect(matchLine({ ...MATCH, state: "pending", reason: "pending_notice" })).toBe("Waiting for confirmation");
    expect(matchLine({ ...MATCH, state: "not_seen", reason: "too_large" })).toBe(
      "Not seen by the last listing: too large",
    );
    expect(matchLine({ ...MATCH, state: "withheld", reason: "unverified_copy" })).toBe(
      "Withheld: no worker verified its source in time",
    );
    expect(matchLine({ ...MATCH, state: "", address: "" })).toBe(`${NOT_ADMITTED} (handbook)`);
    expect(matchLine({ ...MATCH, state: "", source: "" })).toBe(NOT_ADMITTED);
  });

  it("lines a holder by id and date, and one that keeps out only turns", () => {
    expect(holderLine({ entry_id: "sx_1", created_at: "2026-03-04T00:00:00+00:00", whole: true })).toBe(
      "Entry sx_1, 2026-03-04",
    );
    expect(holderLine({ entry_id: "sx_2", created_at: "", whole: false })).toBe(
      "Entry sx_2, date unknown, the person's turns only",
    );
  });

  it("reads a pasted list a line an entry, trimmed, blank lines left out", () => {
    expect(entriesOf(" a \r\n\n b\n  \n")).toEqual(["a", "b"]);
  });
});
