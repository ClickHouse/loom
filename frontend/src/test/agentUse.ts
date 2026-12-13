import type { AgentUseNote, AgentUseRow, CodeAgentUse } from "../api/agentUse";

/** One `code.agent_use` row with every count 0 and savings measured at 0; `over` sets the rest. */
export function reportRow(over: Partial<AgentUseRow> = {}): AgentUseRow {
  return {
    repo: "acme/app",
    namespaces: ["code-app"],
    client: "claude-code",
    week: "2026-11-30",
    checked: 0,
    eligible: 0,
    answered: 0,
    ran_locally: 0,
    no_full_answer: 0,
    observed: 0,
    ran_locally_reasons: [],
    no_full_answer_reasons: [],
    outcomes: { followed: 0, re_ran: 0, worked_around: 0, none: 0 },
    answered_of_eligible: { num: 0, den: 0 },
    answered_of_checked: { num: 0, den: 0 },
    re_ran_or_worked_around: { num: 0, den: 0 },
    tokens_saved_net: 0,
    sessions: 0,
    mcp: { calls: 0, sessions: 0, abstained: 0, followed: 0, fell_back: 0, unattributed_calls: 0 },
    new_ops: { "code.rename_plan": 0, "code.diagram": 0, "code.read:prefix": 0 },
    ...over,
  };
}

/** A note as the report words it. */
export const reportNote = (
  code: string,
  text: string,
  client = "",
  detail: Record<string, string> = {},
): AgentUseNote => ({
  code,
  client,
  text,
  detail,
});

/** A one-repository `code.agent_use` answer: `rows` and `totals` as given, nothing else. */
export function report(over: Partial<CodeAgentUse> = {}): CodeAgentUse {
  return {
    summary: "",
    scope: "repository",
    since: "2026-11-15",
    first_event: null,
    rows: [],
    totals: [],
    top_paths: [],
    sessions_visible: "all",
    empty_reason: "",
    notes: [],
    method: "Est. tokens saved (net): for each answer, the local result it replaced.",
    ...over,
  };
}
