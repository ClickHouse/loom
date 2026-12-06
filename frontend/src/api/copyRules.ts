// The copy rules client: a namespace's rules, the save that stores a rule or replaces the
// caller's own, and the delete. Imported by path, so it loads with the page and not at boot.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

type Scope = Pick<Identity, "org" | "namespace">;

/** What a rule selects: every condition given must hold. One of the first six is given;
 *  `updated_within_days` and `agent` only narrow a rule. A type, not an interface, so it is
 *  also the open record a stored rule's conditions are read as. */
export type CopyRuleConditions = {
  memory_type?: string;
  key_prefix?: string;
  tags_all?: string[];
  tags_any?: string[];
  pinned?: true;
  verified?: true;
  updated_within_days?: number;
  agent?: string;
};

export interface CopyRule {
  rule_id: string;
  /** The namespace the rule reads; fixed for the rule's life. */
  from_namespace: string;
  /** The conditions as stored. A rule the server cannot read may hold keys that
   *  `CopyRuleConditions` does not name. */
  conditions: Record<string, unknown>;
  /** False while the rule is paused. */
  enabled: boolean;
  /** Rises by one each time the conditions change. */
  revision: number;
  /** The subject of the person who saved the rule. */
  owner: string;
  created_at: string;
  updated_at: string;
  /** False when the server cannot read the stored conditions: the rule selects nothing. */
  readable: boolean;
}

/** POST /v1/memory.copy_rule.list: the namespace's live rules, ordered by id. */
export async function listCopyRules(id: Scope, opts: RequestOpts = {}): Promise<{ rules: CopyRule[] }> {
  return post<{ rules: CopyRule[] }>(
    "/v1/memory.copy_rule.list",
    { org: id.org, namespace: id.namespace },
    opts.signal,
  );
}

/** The whole of what a save sends for a rule. */
export interface CopyRuleBody {
  rule_id: string;
  from_namespace: string;
  conditions: Record<string, unknown>;
  enabled: boolean;
}

export interface CopyRuleSaved {
  /** The rule as stored after the call. */
  rule: CopyRule;
  /** True when the call stored a new revision: a new rule, or changed conditions. */
  revised: boolean;
}

/** POST /v1/memory.copy_rule.set: store `rule`, or replace the caller's own rule of that
 *  id. The revision stays when only `enabled` differs from the stored rule. */
export async function setCopyRule(id: Scope, rule: CopyRuleBody): Promise<CopyRuleSaved> {
  return post<CopyRuleSaved>("/v1/memory.copy_rule.set", { org: id.org, namespace: id.namespace, ...rule });
}

/** POST /v1/memory.copy_rule.delete: delete the rule. `deleted` is false when it was
 *  deleted already. No memory is deleted. */
export async function deleteCopyRule(id: Scope, ruleId: string): Promise<{ rule_id: string; deleted: boolean }> {
  return post<{ rule_id: string; deleted: boolean }>("/v1/memory.copy_rule.delete", {
    org: id.org,
    namespace: id.namespace,
    rule_id: ruleId,
  });
}
