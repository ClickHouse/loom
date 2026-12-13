// The code plane's adoption report: how coding agents used the code index, per repository,
// client and week (server/code/api/models_agent_use.py). Imported by path, so it loads with
// the page that uses it and not at boot.
import { post } from "../api";
import type { RequestOpts } from "../api";

/** A rate as its two counts; `den` 0 is no rate. */
export interface Ratio {
  num: number;
  den: number;
}
export interface ReasonCount {
  reason: string;
  count: number;
  /** Estimated tokens of the local results. */
  tokens: number;
}
/** Answers by what the agent did next: the highest follow-up of each. */
export interface Outcomes {
  followed: number;
  re_ran: number;
  worked_around: number;
  none: number;
}
/** The code ops the agent called itself, not through its hook. */
export interface McpUse {
  calls: number;
  sessions: number;
  abstained: number;
  followed: number;
  fell_back: number;
  unattributed_calls: number;
}
export interface AgentUseRow {
  /** The repository's label; "" on a totals row. */
  repo: string;
  namespaces: string[];
  client: string;
  /** The ISO week's Monday ("YYYY-MM-DD", UTC); `since` on a totals row. */
  week: string;
  checked: number;
  eligible: number;
  answered: number;
  ran_locally: number;
  no_full_answer: number;
  observed: number;
  ran_locally_reasons: ReasonCount[];
  no_full_answer_reasons: ReasonCount[];
  outcomes: Outcomes;
  answered_of_eligible: Ratio;
  answered_of_checked: Ratio;
  re_ran_or_worked_around: Ratio;
  /** null: not measured for this client. */
  tokens_saved_net: number | null;
  sessions: number;
  mcp: McpUse;
  /** Keyed "code.rename_plan", "code.diagram" and "code.read:prefix". */
  new_ops: Record<string, number>;
}
/** An answered path agents re-ran or worked around; a restricted namespace's are never listed. */
export interface TopPath {
  namespace: string;
  path: string;
  answers: number;
  re_ran: number;
  worked_around: number;
}
export interface AgentUseNote {
  code: string;
  client: string;
  text: string;
  detail: Record<string, string>;
}
export interface CodeAgentUse {
  summary: string;
  scope: "repository" | "repo_group" | "readable";
  since: string;
  first_event: string | null;
  rows: AgentUseRow[];
  totals: AgentUseRow[];
  top_paths: TopPath[];
  sessions_visible: "all" | "own";
  empty_reason: string;
  notes: AgentUseNote[];
  method: string;
}

/** The windows a report offers, in days (`since_days`: 1 to 180). */
export const AGENT_USE_WINDOWS = [7, 28, 90, 180] as const;
export const AGENT_USE_DEFAULT_DAYS = 28;

/** POST /v1/code.agent_use: one repository's report, every indexed branch of it unless
 *  `branch` names one, for every client unless `client` names one. */
export async function codeAgentUse(
  q: { org: string; namespace: string; branch?: string; since_days?: number; client?: string },
  opts: RequestOpts = {},
): Promise<CodeAgentUse> {
  return post<CodeAgentUse>(
    "/v1/code.agent_use",
    {
      org: q.org,
      namespace: q.namespace,
      branch: q.branch ?? "",
      since_days: q.since_days ?? AGENT_USE_DEFAULT_DAYS,
      client: q.client ?? "",
    },
    opts.signal,
  );
}
