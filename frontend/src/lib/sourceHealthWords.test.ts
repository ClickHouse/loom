import { describe, expect, it } from "vitest";
import { REASON_WORDS, STATE_WORDS as LEG_WORDS } from "./coverageWords";
import type { ProbeStatus } from "./knowledgeSources";
import {
  breakerCell,
  breakerReason,
  failuresCell,
  freshnessCell,
  LIVE_COLUMNS,
  outcomeSummary,
  outcomeWord,
  PROBE_WORDS,
  probeCell,
  SOURCE_STATES,
  STATE_WORDS,
  stateWords,
  SYNCED_COLUMNS,
  totalsLine,
} from "./sourceHealthWords";

describe("columns", () => {
  it("names the synced and the live columns in order, with no in-flight column", () => {
    expect(SYNCED_COLUMNS).toEqual([
      "Namespace",
      "Name",
      "Kind",
      "State",
      "Last synced",
      "First complete",
      "Progress",
      "Success age / bound",
      "Rate",
      "Failures",
      "Probe",
    ]);
    expect(LIVE_COLUMNS).toEqual(["Namespace", "Name", "Engine", "Breaker", "Outcomes (24 h)"]);
  });
});

describe("stateWords", () => {
  it("words each source state, and reads a later one as its code", () => {
    for (const state of ["current", "behind", "not_syncing", "paused", "unknown", "failed"])
      expect(stateWords(state)).toBe(STATE_WORDS[state]);
    expect(stateWords("drifting")).toBe("drifting");
    expect(stateWords("constructor")).toBe("constructor");
  });

  it("lists the five source states for the filter, each worded, and not a live card's failed", () => {
    expect(SOURCE_STATES).toEqual(["current", "behind", "not_syncing", "paused", "unknown"]);
    for (const state of SOURCE_STATES) expect(stateWords(state)).not.toBe(state);
  });
});

describe("freshnessCell", () => {
  it("reads the success age against the bound as durations", () => {
    expect(freshnessCell(7_200, 10_800)).toBe("2h 0m / 3h 0m");
    expect(freshnessCell(2_700, 3 * 86_400)).toBe("45m 0s / 3d 0h");
    expect(freshnessCell(0, 600)).toBe("0s / 10m 0s");
  });

  it("reads a side with no value as a dash, and one dash with neither", () => {
    expect(freshnessCell(null, 10_800)).toBe("— / 3h 0m");
    expect(freshnessCell(7_200, null)).toBe("2h 0m / —");
    expect(freshnessCell(7_200, 0)).toBe("2h 0m / —");
    expect(freshnessCell(null, null)).toBe("—");
    expect(freshnessCell(null, 0)).toBe("—");
  });
});

describe("failuresCell", () => {
  it("words each class above 0, none with all at 0, and a dash with no counts", () => {
    expect(failuresCell({ item: 3, dependency: 12, queued: 5 })).toBe(
      "3 failed (item) · 12 failed (dependency) · 5 queued",
    );
    expect(failuresCell({ item: 0, dependency: 4, queued: 0 })).toBe("4 failed (dependency)");
    expect(failuresCell({ item: 0, dependency: 0, queued: 0 })).toBe("none");
    expect(failuresCell(null)).toBe("—");
    expect(failuresCell(undefined)).toBe("—");
  });
});

describe("probeCell", () => {
  const probe = (status: string, failures = 0, reason = "") => ({
    status,
    at: "2026-03-01T10:00:00Z",
    failures,
    reason,
  });

  it("words each probe status, with when it ended", () => {
    const words: Record<ProbeStatus, string> = {
      ok: "Passed",
      failed: "Failed",
      timeout: "Timed out",
      unconfigured: "No probe for this kind",
      skipped: "Skipped",
    };
    expect(PROBE_WORDS).toEqual(words);
    for (const [status, text] of Object.entries(words))
      expect(probeCell(probe(status))).toEqual({ words: text, at: "2026-03-01T10:00:00Z" });
  });

  it("counts the failures in a row above one, and follows them with the reason's words", () => {
    expect(probeCell(probe("failed", 3)).words).toBe("Failed ×3");
    expect(probeCell(probe("failed", 1)).words).toBe("Failed");
    expect(probeCell(probe("failed", 3, "credential_refused")).words).toBe("Failed ×3: credential refused");
    expect(probeCell(probe("failed", 2, "credential_invalid")).words).toBe(
      "Failed ×2: stored credential does not open",
    );
    expect(probeCell(probe("failed", 1, "unreachable")).words).toBe("Failed: unreachable");
    expect(probeCell(probe("skipped", 0, "rate_limited")).words).toBe("Skipped: rate limit reached");
    expect(probeCell(probe("skipped", 0, "budget_unavailable")).words).toBe("Skipped: rate limit could not be checked");
    expect(probeCell(probe("failed", 3, "unknown_user")).words).toBe(
      "Failed ×3: a person it reads is unknown to the upstream",
    );
    expect(probeCell(probe("timeout", 1, "timeout")).words).toBe("Timed out");
    expect(probeCell(probe("timeout", 4, "timeout")).words).toBe("Timed out ×4");
    expect(probeCell(probe("unconfigured", 0, "kind_unsupported")).words).toBe("No probe for this kind");
  });

  it("adds nothing for a reason with no words, and reads a later status as its code", () => {
    expect(probeCell(probe("failed", 3, "later_code")).words).toBe("Failed ×3");
    expect(probeCell(probe("failed", 3, "constructor")).words).toBe("Failed ×3");
    expect(probeCell(probe("deferred")).words).toBe("deferred");
  });

  it("reads a dash with no time before a probe", () => {
    expect(probeCell(null)).toEqual({ words: "—", at: null });
    expect(probeCell(undefined)).toEqual({ words: "—", at: null });
  });
});

describe("totalsLine", () => {
  it("counts the sources and the failing ones, singular and plural", () => {
    expect(totalsLine({ sources: 7, failing: 2 })).toBe("7 sources · 2 failing");
    expect(totalsLine({ sources: 1, failing: 0 })).toBe("1 source · 0 failing");
    expect(totalsLine({ sources: 0, failing: 0 })).toBe("0 sources · 0 failing");
  });
});

describe("outcomeWord", () => {
  it("reads a leg state and its reason in the generated coverage words", () => {
    expect(outcomeWord("cut_off:deadline")).toBe(`${LEG_WORDS.cut_off} (${REASON_WORDS.deadline})`);
    expect(outcomeWord("unavailable:timeout")).toBe(`${LEG_WORDS.unavailable} (${REASON_WORDS.timeout})`);
  });

  it("reads a state with no words as its code, and adds nothing for an error code", () => {
    expect(outcomeWord("searched")).toBe("searched");
    expect(outcomeWord("unavailable:BACKEND_UNAVAILABLE")).toBe(LEG_WORDS.unavailable);
    expect(outcomeWord("later_state")).toBe("later_state");
  });
});

describe("outcomeSummary", () => {
  it("sums keys that read alike, keeps the three largest and breaks ties by words", () => {
    const summary = outcomeSummary({
      searched: 120,
      "unavailable:BACKEND_UNAVAILABLE": 3,
      "unavailable:OTHER_CODE": 2,
      "cut_off:deadline": 5,
      refused: 5,
      skipped: 1,
    });
    const cut = `${LEG_WORDS.cut_off} (${REASON_WORDS.deadline})`;
    const [first, second] = [cut, LEG_WORDS.refused].sort((a, b) => a.localeCompare(b));
    expect(summary).toBe(`searched 120 · ${first} 5 · ${second} 5`);
    expect(outcomeSummary({ "unavailable:A": 3, "unavailable:B": 4 })).toBe(`${LEG_WORDS.unavailable} 7`);
  });

  it("reads none with no outcome", () => {
    expect(outcomeSummary({})).toBe("none");
    expect(outcomeSummary({ searched: 0 })).toBe("none");
  });
});

describe("breakerReason", () => {
  it("is the largest failing outcome, never the open breaker's own refusals", () => {
    expect(
      breakerReason({ "unavailable:breaker_open": 40, "unavailable:timeout": 6, rate_limited: 2, searched: 90 }),
    ).toBe(`${LEG_WORDS.unavailable} (${REASON_WORDS.timeout})`);
    expect(breakerReason({ rate_limited: 9, "unavailable:timeout": 2 })).toBe(LEG_WORDS.rate_limited);
  });

  it("is null with no failure", () => {
    expect(breakerReason({ searched: 10, "unavailable:breaker_open": 4 })).toBeNull();
    expect(breakerReason({})).toBeNull();
  });
});

describe("breakerCell", () => {
  const at = "2026-03-01T10:00:00Z";
  it("words a closed and a half open breaker with no time", () => {
    expect(breakerCell({ breaker: "closed", opened_at: null, outcomes_24h: {} })).toEqual({
      words: "Closed",
      since: null,
    });
    expect(breakerCell({ breaker: "half_open", opened_at: at, outcomes_24h: {} })).toEqual({
      words: "Half open",
      since: null,
    });
  });

  it("words an open breaker with its likeliest reason and when it opened", () => {
    expect(breakerCell({ breaker: "open", opened_at: at, outcomes_24h: { "unavailable:timeout": 3 } })).toEqual({
      words: `Open: ${LEG_WORDS.unavailable} (${REASON_WORDS.timeout})`,
      since: at,
    });
    expect(breakerCell({ breaker: "open", opened_at: at, outcomes_24h: { searched: 4 } })).toEqual({
      words: "Open",
      since: at,
    });
  });

  it("reads a later breaker state as its code", () => {
    expect(breakerCell({ breaker: "draining", opened_at: null, outcomes_24h: {} }).words).toBe("draining");
  });
});
