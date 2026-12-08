// The correction clients, imported from here rather than through the `api.ts` barrel: only
// the Review queue's Corrections tab calls them.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

type Scope = Pick<Identity, "org" | "namespace">;

/** One correction as the list serves it. `state`, `result` and `plan_state` are the
 *  server's codes; a code this build does not know is drawn as sent. */
export interface CorrectionRow {
  correction_id: string;
  state: string;
  /** "" while the correction is open or cancelled. */
  result?: string;
  /** "" with no plan. */
  plan_state?: string;
  plan_items?: number;
  applied_items?: number;
  opened_by: string;
  attempt: number;
  cost_usd?: number;
  /** Open, with no write for longer than its `max_idle_s`. */
  interrupted?: boolean;
  opened_at: string;
  updated_at: string;
}

/** A reference with the revision that was read. The revision is declared as its decimal
 *  text alone: a memory version is above 2^53, which JSON parsing rounds in the number the
 *  server sends beside it. */
export interface CorrectionReference {
  /** "" for a record the caller cannot read now. */
  ref: string;
  kind: string;
  /** "0" for a kind with no revision and for a reference that was not read. */
  revision_text?: string;
  /** null for a reference that was not read and for a record the caller cannot read now. */
  changed_since?: boolean | null;
}

/** A reference one stage inspected: `read`, `missing` or `unreadable`. */
export interface CorrectionInspected extends CorrectionReference {
  state: string;
}

/** A source the host read under its own credentials. The server read none of it. */
export interface CorrectionExternal {
  label: string;
  address?: string;
  state: string;
}

export interface CorrectionStage {
  stage: string;
  outcome: string;
  reason?: string;
  inspected?: CorrectionInspected[];
  external?: CorrectionExternal[];
  outputs?: string[];
  cost: { usd?: number; input_tokens?: number; output_tokens?: number; model?: string; source: string };
}

export interface CorrectionLimits {
  max_stages: number;
  max_refs: number;
  max_usd: number;
  max_idle_s: number;
}

/** One correction as its opener or an administrator reads it. */
export interface CorrectionDetail extends CorrectionRow {
  limits: CorrectionLimits;
  inputs?: CorrectionReference[];
  stages?: CorrectionStage[];
  /** The review calls the caller may make now, each named by its op's last word. */
  actions?: string[];
  /** For each review call not offered, one reason code. */
  action_reasons?: Record<string, string>;
}

export interface CorrectionList {
  items?: CorrectionRow[];
  /** "" on the last page. */
  next_cursor?: string;
}

/** The filters of `knowledge.corrections.list` the tab sends. */
export interface CorrectionAsk {
  states?: string[];
  plan_states?: string[];
  interrupted?: boolean;
}

/** POST /v1/knowledge.corrections.list (writer): the namespace's corrections for an
 *  administrator, the caller's own for anyone else, the latest change first. The server
 *  decides whose corrections the caller reads: no opener is named here. */
export async function listCorrections(
  id: Scope,
  opts: { ask: CorrectionAsk; limit: number; cursor?: string } & RequestOpts,
): Promise<CorrectionList> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    ...opts.ask,
    limit: opts.limit,
    ...(opts.cursor ? { cursor: opts.cursor } : {}),
  };
  return post<CorrectionList>("/v1/knowledge.corrections.list", body, opts.signal);
}

/** POST /v1/knowledge.corrections.get (writer): one correction. `found` is false, with no
 *  refusal, for a correction that does not exist and for one the caller may not read. */
export async function getCorrection(
  id: Scope,
  correctionId: string,
  opts: RequestOpts = {},
): Promise<{ found: boolean; correction?: CorrectionDetail | null }> {
  return post(
    "/v1/knowledge.corrections.get",
    { org: id.org, namespace: id.namespace, correction_id: correctionId },
    opts.signal,
  );
}

/** POST /v1/knowledge.corrections.cancel (writer): end an open correction with a reason. */
export async function cancelCorrection(
  id: Scope,
  correctionId: string,
  reason: string,
): Promise<{ correction: CorrectionDetail }> {
  return post("/v1/knowledge.corrections.cancel", {
    org: id.org,
    namespace: id.namespace,
    correction_id: correctionId,
    reason,
  });
}
