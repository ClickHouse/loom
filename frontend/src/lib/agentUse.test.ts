import { describe, expect, it } from "vitest";
import type { CodeRepoSummary } from "../api";
import { reportRow } from "../test/agentUse";
import { codeRepoFixture } from "../test/codeRepos";
import {
  branchLabel,
  byChecked,
  byWeek,
  decisionBadge,
  isReportTooBig,
  ofText,
  share,
  sumRows,
  tokensText,
} from "./agentUse";
import { ApiError } from "./errors";

// The Agent use tab's arithmetic: every rate is a pair of counts, so sums stay exact, and a
// figure that is not measured stays null, never 0.

const claude = reportRow({
  checked: 800,
  eligible: 10,
  answered: 9,
  ran_locally: 790,
  no_full_answer: 1,
  ran_locally_reasons: [
    { reason: "modified", count: 5, tokens: 100 },
    { reason: "shunt_off", count: 2, tokens: 10 },
  ],
  no_full_answer_reasons: [{ reason: "index_empty", count: 1, tokens: 7 }],
  outcomes: { followed: 6, re_ran: 1, worked_around: 1, none: 1 },
  answered_of_eligible: { num: 9, den: 10 },
  answered_of_checked: { num: 9, den: 800 },
  re_ran_or_worked_around: { num: 2, den: 9 },
  tokens_saved_net: 1200,
  sessions: 4,
  mcp: { calls: 3, sessions: 2, abstained: 1, followed: 1, fell_back: 0, unattributed_calls: 0 },
  new_ops: { "code.rename_plan": 1, "code.diagram": 0, "code.read:prefix": 2 },
});
const codex = reportRow({
  client: "codex",
  checked: 100,
  eligible: 2,
  answered: 2,
  ran_locally: 98,
  ran_locally_reasons: [{ reason: "modified", count: 2, tokens: 50 }],
  outcomes: { followed: 1, re_ran: 0, worked_around: 1, none: 0 },
  answered_of_eligible: { num: 2, den: 2 },
  answered_of_checked: { num: 2, den: 100 },
  re_ran_or_worked_around: { num: 1, den: 2 },
  tokens_saved_net: -300,
  sessions: 1,
  mcp: { calls: 1, sessions: 1, abstained: 0, followed: 0, fell_back: 1, unattributed_calls: 1 },
});

describe("sumRows", () => {
  it("sums counts, both counts of each rate, outcomes, code tool calls and newer tools", () => {
    const sum = sumRows([claude, codex]);
    expect(sum).toMatchObject({
      checked: 900,
      eligible: 12,
      answered: 11,
      ran_locally: 888,
      no_full_answer: 1,
      sessions: 5,
      answered_of_eligible: { num: 11, den: 12 },
      answered_of_checked: { num: 11, den: 900 },
      re_ran_or_worked_around: { num: 3, den: 11 },
      outcomes: { followed: 7, re_ran: 1, worked_around: 2, none: 1 },
      mcp: { calls: 4, sessions: 3, abstained: 1, followed: 1, fell_back: 1, unattributed_calls: 1 },
      new_ops: { "code.rename_plan": 1, "code.diagram": 0, "code.read:prefix": 2 },
    });
  });

  it("merges reasons by code, counts and tokens summed, most first", () => {
    const sum = sumRows([claude, codex]);
    expect(sum.ran_locally_reasons).toEqual([
      { reason: "modified", count: 7, tokens: 150 },
      { reason: "shunt_off", count: 2, tokens: 10 },
    ]);
    expect(sum.no_full_answer_reasons).toEqual([{ reason: "index_empty", count: 1, tokens: 7 }]);
    // The rows it read are left as they were.
    expect(claude.ran_locally_reasons[0]).toEqual({ reason: "modified", count: 5, tokens: 100 });
  });

  it("keeps a negative total negative", () => {
    expect(sumRows([claude, codex]).tokens_saved_net).toBe(900);
    expect(sumRows([codex]).tokens_saved_net).toBe(-300);
  });

  it("is null when no summed row is measured, and lists the clients left out in client order", () => {
    const cursor = reportRow({ client: "cursor", checked: 5, tokens_saved_net: null });
    const copilot = reportRow({ client: "copilot", checked: 3, tokens_saved_net: null });
    // An MCP-only row checks nothing, so nothing is left out of a figure for it.
    const mcp = reportRow({ client: "mcp", tokens_saved_net: null });
    expect(sumRows([cursor, copilot, mcp])).toMatchObject({
      tokens_saved_net: null,
      unmeasured: ["cursor", "copilot"],
    });
    expect(sumRows([cursor, codex, copilot])).toMatchObject({
      tokens_saved_net: -300,
      unmeasured: ["cursor", "copilot"],
    });
  });

  it("of nothing is zero, with no rate and nothing measured", () => {
    expect(sumRows([])).toMatchObject({ checked: 0, answered_of_eligible: { num: 0, den: 0 }, tokens_saved_net: null });
  });
});

describe("byWeek and byChecked", () => {
  it("sums each week's clients, newest week first", () => {
    const old = reportRow({ week: "2026-11-23", checked: 4 });
    const weeks = byWeek([old, claude, codex]);
    expect(weeks.map((w) => w.week)).toEqual(["2026-11-30", "2026-11-23"]);
    expect(weeks[0].sum.checked).toBe(900);
    expect(weeks[1].sum.checked).toBe(4);
  });

  it("orders rows by calls checked, then in client order", () => {
    const sdk = reportRow({ client: "sdk" });
    const mcp = reportRow({ client: "mcp" });
    expect(byChecked([sdk, codex, mcp, claude]).map((r) => r.client)).toEqual(["claude-code", "codex", "mcp", "sdk"]);
  });
});

describe("rates and figures in words", () => {
  it("prints a rate as its two counts", () => {
    expect(ofText({ num: 11, den: 12 }, "eligible")).toBe("11 of 12 eligible");
    expect(ofText({ num: 0, den: 0 }, "eligible")).toBe("0 of 0 eligible");
    expect(ofText({ num: 1100, den: 9000 }, "checked")).toBe("1,100 of 9,000 checked");
  });

  it("gives a share from 0 to 1, 0 without a rate", () => {
    expect(share({ num: 3, den: 4 })).toBe(0.75);
    expect(share({ num: 0, den: 0 })).toBe(0);
  });

  it("says not measured for null, never 0", () => {
    expect(tokensText({ tokens_saved_net: null })).toBe("not measured");
    expect(tokensText({ tokens_saved_net: 0 })).toBe("0");
    expect(tokensText({ tokens_saved_net: -1200 })).toBe("-1,200");
  });
});

describe("decisionBadge", () => {
  it("words the decision and its reason, with the code in the tip", () => {
    expect(decisionBadge("ran_locally", "modified")).toEqual({
      text: "ran locally: changed in the working tree",
      tip: "The file has uncommitted changes in the checkout, so the index cannot describe it. Code: modified.",
      state: "neutral",
    });
  });

  it("drops the decision where a heading says it", () => {
    expect(decisionBadge("no_full_answer", "index_empty", false).text).toBe("the index found nothing");
  });

  it("shows a reason it has no words for as its code", () => {
    expect(decisionBadge("ran_locally", "brand_new", false)).toEqual({
      text: "brand_new",
      tip: "Code: brand_new.",
      state: "neutral",
    });
  });

  it("words a decision without a reason, an answer in the info state", () => {
    expect(decisionBadge("answered", "")).toEqual({
      text: "answered from the index",
      tip: "Code: answered.",
      state: "info",
    });
    expect(decisionBadge("observed", "refusal_unverified").state).toBe("neutral");
  });
});

describe("isReportTooBig and branchLabel", () => {
  it("is the report's 422 only", () => {
    expect(isReportTooBig(new ApiError({ status: 422, code: "SCOPE_TOO_LARGE" }))).toBe(true);
    expect(isReportTooBig(new ApiError({ status: 422, code: "VALIDATION_FAILED" }))).toBe(false);
    expect(isReportTooBig(new ApiError({ status: 503, code: "OVERLOADED" }))).toBe(false);
    expect(isReportTooBig(new Error("SCOPE_TOO_LARGE"))).toBe(false);
  });

  it("names a branch namespace by its branch, else by itself", () => {
    const siblings: CodeRepoSummary[] = [
      codeRepoFixture,
      { ...codeRepoFixture, namespace: "code-app-dev", branch: "dev" },
    ];
    expect(branchLabel("code-app-dev", siblings)).toBe("dev");
    expect(branchLabel("code-gone", siblings)).toBe("code-gone");
  });
});
