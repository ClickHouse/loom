import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { repositoryText } from "../test/opNames";
import { costOf, sessionCost } from "../test/session";
import {
  compactTokens,
  costLine,
  coverageLines,
  displayCents,
  dollars,
  noMemoryLine,
  silentLine,
  triggerText,
} from "./sessionWords";

interface CentsCase {
  usd: number[];
  cents: number[];
  total: number;
}
// The cases `loom session show` rounds by; null in a frontend-only checkout.
const text = await repositoryText("tests", "fixtures/session_receipt/cents.json");

describe("a session's cost in words", () => {
  it("cents add up", () => {
    if (text === null) return;
    for (const { usd, cents, total } of JSON.parse(text) as CentsCase[]) {
      expect(displayCents(usd), String(usd)).toEqual([cents, total]);
      expect(cents.reduce((a, b) => a + b, 0)).toBe(total);
    }
  });

  it("prints an amount below a cent as one, and none as none", () => {
    expect([dollars(0, 0.004), dollars(0, 0), dollars(123456, 1234.56, "$")]).toEqual([
      "under 0.01",
      "0.00",
      "$1,234.56",
    ]);
  });

  it("the cost line of each case", () => {
    expect(costLine(sessionCost(), "claude-code")).toBe("Cost $4.16: agent model $4.12, Loom $0.04.");
    expect(costLine(sessionCost({ partial: ["subagents_not_counted"] }), "claude-code")).toBe(
      "At least $4.16: subagents are not counted. Agent model $4.12, Loom $0.04.",
    );
    expect(costLine(sessionCost({ partial: ["starts_before", "a_newer_reason"] }), "claude-code")).toBe(
      "At least $4.16: the session began before what was read; something is left out. Agent model $4.12, Loom $0.04.",
    );
    // Two reasons this build has no words for are said once.
    expect(costLine(sessionCost({ partial: ["a_newer_reason", "another"] }), "claude-code")).toMatch(
      /^At least \$4\.16: something is left out\. /,
    );
    const noTurns = { agent_model: null, total: null, partial: ["no_agent_turns"] };
    expect(costLine(sessionCost(noTurns), "codex")).toBe("Loom $0.04. Codex does not report what its own model cost.");
    expect(costLine(sessionCost(noTurns), "")).toBe("Loom $0.04. The client does not report what its own model cost.");
    expect(costLine(sessionCost(noTurns), "sdk")).toMatch(/ The client does not report /);
    expect(costLine(sessionCost({ ...noTurns, partial: ["no_agent_turns", "unpriced_model"] }), "codex")).toBe(
      "Loom at least $0.04: a model has no price. Codex does not report what its own model cost.",
    );
    // The turns of a client that reports them are posted as each ends.
    expect(costLine(sessionCost({ ...noTurns, partial: ["no_agent_turns", "session_open"] }), "claude-code")).toBe(
      "Loom at least $0.04: the session is still running. No turn of the agent's own model is reported yet.",
    );
    expect(costLine(sessionCost({ ...noTurns, partial: ["no_agent_turns", "session_open"] }), "codex")).toBe(
      "Loom at least $0.04: the session is still running. Codex does not report what its own model cost.",
    );
    const little = { loom_requests: costOf(0.001), loom_background: costOf(0.002) };
    expect(costLine(sessionCost({ ...noTurns, ...little }), "codex")).toMatch(/^Loom under \$0\.01\. /);
    expect(costLine(sessionCost(little), "claude-code")).toMatch(/, Loom under \$0\.01\.$/);
  });

  it("prints a token count short", () => {
    expect([0, 820, 999, 1000, 38_400, 999_499, 999_500, 1_249_999].map(compactTokens)).toEqual([
      "-",
      "820",
      "999",
      "1k",
      "38k",
      "999k",
      "1.0M",
      "1.2M",
    ]);
  });
});

describe("why Loom stayed silent", () => {
  const silent = (by_reason: Record<string, number>, over = {}) => ({
    running: false,
    silent_known: true,
    silent: { total: Object.values(by_reason).reduce((a, b) => a + b, 0), by_reason },
    ...over,
  });

  it("silent parts add up", () => {
    expect(silentLine(silent({ limit: 1, same_topic: 9, not_confident: 2 }))).toBe(
      "Loom stayed silent 12 times: 9 on the same topic, 2 with no confident match, 1 past the limit of 4.",
    );
    expect(silentLine(silent({ a_newer_reason: 2, same_topic: 1, another: 1 }))).toBe(
      "Loom stayed silent 4 times: 3 for another reason, 1 on the same topic.",
    );
    expect(silentLine(silent({ paused: 1 }))).toBe("Loom stayed silent 1 time: 1 during a pause.");
  });

  it("says nothing it does not know", () => {
    expect(silentLine(silent({}))).toBeNull();
    expect(silentLine(silent({}, { silent_known: false }))).toBeNull();
    expect(silentLine(silent({}, { silent_known: false, running: true }))).toBe(
      "Silent recalls are counted when the session ends.",
    );
  });
});

describe("what began a read", () => {
  it.each([
    ["session_start", "", "At the start of the session"],
    ["first_prompt", "", "For the first prompt"],
    ["topic", "", "Because the topic changed"],
    ["error", "make test", "Because `make test` failed"],
    ["error", "", "Because a command failed"],
    ["file", "src/api/auth.py", "Because the agent opened `auth.py`"],
    ["file", "", "Because the agent opened a file"],
    ["subagent", "", "For a subagent"],
    ["agent_search", "", "The agent searched"],
    ["unknown", "", "Trigger not recorded"],
    ["a_newer_trigger", "x", "Trigger not recorded"],
    ["error", "a`b", "Because `a'b` failed"],
  ])("%s of %j", (trigger, cause, words) => {
    expect(triggerText({ trigger, cause })).toBe(words);
  });
});

describe("why no memory step is listed", () => {
  it("says that none was served only of the caller's own session", () => {
    expect(noMemoryLine({ empty_reason: "" }, "claude-code", true, false)).toBe(
      "Loom served no memory in this session.",
    );
    expect(noMemoryLine({ empty_reason: "" }, "claude-code", false, false)).toBe(
      "You see no memory step of this session. You see those of your own calls; an administrator of the memory's namespace sees everyone's.",
    );
    // An answer that names no such session is the same for one that is not the caller's to see.
    expect(noMemoryLine({ empty_reason: "no_such_session" }, "claude-code", true, false)).toMatch(
      /^You see no memory step or cost of /,
    );
  });

  it("names no one who sees more to a caller who sees everyone's", () => {
    expect(noMemoryLine({ empty_reason: "" }, "claude-code", false, true)).toBe(
      "Loom served no memory in this session.",
    );
    expect(noMemoryLine({ empty_reason: "no_such_session" }, "claude-code", false, true)).toBe(
      "You see no memory step or cost of this session.",
    );
  });

  it.each(["codex", "cursor", ""])(
    "does not say that none was served by a client that names no session: %j",
    (client) => {
      expect(noMemoryLine({ empty_reason: "" }, client, true, false)).toBeNull();
      expect(noMemoryLine({ empty_reason: "" }, client, false, true)).toBeNull();
      expect(noMemoryLine({ empty_reason: "" }, client, false, false)).toMatch(/^You see no memory step of /);
    },
  );
});

describe("what the memory reads may lack", () => {
  beforeEach(() => vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-10T12:00:00Z") }));
  afterEach(() => vi.useRealTimers());

  it("is a sentence each, and none for whole reads", () => {
    const whole = { receipts_on: true, kept_since: null, truncated: false, starts_before: false };
    expect(coverageLines(whole)).toEqual([]);
    expect(
      coverageLines({ ...whole, receipts_on: false, kept_since: "2026-11-12T23:30:00Z", starts_before: true }),
    ).toEqual([
      "Memory reads are not recorded on this server. An operator can turn that on.",
      "Memory reads before 12 November are no longer kept.",
      "The session began before what was read; earlier steps are missing.",
    ]);
    expect(coverageLines({ ...whole, kept_since: "2025-11-12T00:30:00Z" })).toEqual([
      "Memory reads before 12 November 2025 are no longer kept.",
    ]);
  });
});
