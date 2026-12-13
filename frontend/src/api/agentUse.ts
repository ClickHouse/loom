// The code plane's adoption report, how coding agents used the code index per repository,
// client and week, and its session list (server/code/api/models_agent_use.py). Imported by
// path, so it loads with the page that uses it and not at boot.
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

/** One coding-agent session the caller may see: everyone's on a repository it maintains,
 *  its own elsewhere. */
export interface AgentSessionRow {
  session_id: string;
  /** The client of the session's latest event or call. */
  client: string;
  /** Who ran the session: the principal of its latest row. */
  actor: string;
  /** The session is the caller's own. */
  own: boolean;
  first_ts: string;
  last_ts: string;
  /** The session's namespaces, the first 16 by name. */
  namespaces: string[];
  checked: number;
  answered: number;
  re_ran: number;
  worked_around: number;
  /** Code ops the agent called itself. */
  mcp_calls: number;
}
export interface CodeAgentSessions {
  sessions: AgentSessionRow[];
  /** Pass as `cursor` for the next page; "" at the end. */
  next_cursor: string;
  visible: "all" | "own";
  empty_reason: string;
}

/** Sessions per page (`limit`: 1 to 200). */
export const AGENT_SESSIONS_PAGE = 50;

/** POST /v1/code.agent_sessions: one page of a repository's sessions, latest first, or of
 *  every repository the caller reads when `namespace` is empty. A later page sends the
 *  same filters with the previous page's `next_cursor`. */
export async function codeAgentSessions(
  q: { org: string; namespace?: string; branch?: string; since_days?: number; client?: string; cursor?: string },
  opts: RequestOpts = {},
): Promise<CodeAgentSessions> {
  return post<CodeAgentSessions>(
    "/v1/code.agent_sessions",
    {
      org: q.org,
      namespace: q.namespace ?? "",
      branch: q.branch ?? "",
      since_days: q.since_days ?? AGENT_USE_DEFAULT_DAYS,
      client: q.client ?? "",
      limit: AGENT_SESSIONS_PAGE,
      cursor: q.cursor ?? "",
    },
    opts.signal,
  );
}
