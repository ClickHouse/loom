// What a copy rule selects, in words, and what the rule dialog's fields send. The one
// place the wording lives: the Copy rules page and its dialog both read it.
import type { CopyRule, CopyRuleConditions } from "../api/copyRules";

/** A rule's name as the server takes one (`server/memory/domain/copy_rules.py`). */
export const RULE_ID = /^[a-z0-9][a-z0-9_-]{0,63}$/;

/** The server's bounds on a condition's text, a tag list and the update window. */
export const LIMITS = { text: 256, tags: 50, days: 3650 } as const;

/** The types the dialog offers. A profile and a definition are never copied by a rule, and
 *  a rule saved elsewhere with another type keeps it. */
export const RULE_TYPES = ["semantic", "preference", "procedural", "decision", "reflection", "episodic"] as const;

/** What a row says in place of a rule's conditions when they cannot be read. */
export const UNREADABLE = "This server cannot read what this rule selects.";

/** What the page, and its dialog, say on a server that does not serve copy rules (a replica
 *  of the build before them, during a rolling upgrade). */
export const COPY_RULES_ABSENT = "Copy rules are not available on this deployment yet.";

const isText = (v: unknown): v is string => typeof v === "string" && v !== "";
const isTags = (v: unknown): v is string[] => Array.isArray(v) && v.length > 0 && v.every(isText);

/** Each condition's words, in the order a rule states them; null for a value the condition
 *  does not take. */
const WORDS: Record<keyof CopyRuleConditions, (v: unknown) => string | null> = {
  memory_type: (v) => (isText(v) ? `type ${v}` : null),
  key_prefix: (v) => (isText(v) ? `key starts with ${v}` : null),
  tags_all: (v) => (isTags(v) ? `has all of: ${v.join(", ")}` : null),
  tags_any: (v) => (isTags(v) ? `has any of: ${v.join(", ")}` : null),
  pinned: (v) => (v === true ? "pinned" : null),
  verified: (v) => (v === true ? "verified by another person" : null),
  updated_within_days: (v) =>
    typeof v === "number" && Number.isInteger(v) && v >= 1
      ? v === 1
        ? "updated in the last day"
        : `updated in the last ${v} days`
      : null,
  agent: (v) => (isText(v) ? `from agent ${v}` : null),
};

const KNOWN = Object.keys(WORDS) as (keyof CopyRuleConditions)[];

/** The conditions that select; the update window and the agent only narrow a rule. */
const SELECTING = ["memory_type", "key_prefix", "tags_all", "tags_any", "pinned", "verified"] as const;

/** Whether the conditions hold one that selects. */
export function selects(conditions: Record<string, unknown>): boolean {
  return SELECTING.some((k) => conditions[k] !== undefined);
}

/** The sentence for what `conditions` select, or null when they cannot be read: a condition
 *  this dashboard does not know, a value a condition does not take, or none that selects.
 *  Never the conditions it does know alone: they would read as a wider rule. */
export function conditionsWords(conditions: Record<string, unknown>): string | null {
  if (!selects(conditions) || Object.keys(conditions).some((k) => !Object.hasOwn(WORDS, k))) return null;
  const parts = KNOWN.filter((k) => conditions[k] !== undefined).map((k) => WORDS[k](conditions[k]));
  return parts.every((p) => p !== null) ? parts.join("; ") : null;
}

/** What `rule` selects, or null for a rule the server marks unreadable or whose conditions
 *  this dashboard cannot word. */
export function ruleWords(rule: Pick<CopyRule, "conditions" | "readable">): string | null {
  return rule.readable === true ? conditionsWords(rule.conditions) : null;
}

/** The dialog's condition fields. */
export interface ConditionsForm {
  /** "" for any type. */
  type: string;
  keyPrefix: string;
  tagsAll: string[];
  tagsAny: string[];
  pinned: boolean;
  verified: boolean;
  /** The window as typed; "" for none. */
  days: string;
  agent: string;
}

export const EMPTY_FORM: ConditionsForm = {
  type: "",
  keyPrefix: "",
  tagsAll: [],
  tagsAny: [],
  pinned: false,
  verified: false,
  days: "",
  agent: "",
};

/** The conditions the fields state: only the ones that are set. A key prefix and an agent
 *  go as the field holds them: the server stores and matches both as given, so a stored
 *  space at either end is part of the rule, and a save without it would select other keys. */
export function toConditions(form: ConditionsForm): CopyRuleConditions {
  const days = form.days.trim();
  return {
    ...(form.type && { memory_type: form.type }),
    ...(form.keyPrefix.trim() && { key_prefix: form.keyPrefix }),
    ...(form.tagsAll.length > 0 && { tags_all: form.tagsAll }),
    ...(form.tagsAny.length > 0 && { tags_any: form.tagsAny }),
    ...(form.pinned && { pinned: true as const }),
    ...(form.verified && { verified: true as const }),
    ...(days && { updated_within_days: Number(days) }),
    ...(form.agent.trim() && { agent: form.agent }),
  };
}

/** The fields for a readable rule's stored conditions. */
export function formOf(conditions: CopyRuleConditions): ConditionsForm {
  return {
    type: conditions.memory_type ?? "",
    keyPrefix: conditions.key_prefix ?? "",
    tagsAll: conditions.tags_all ?? [],
    tagsAny: conditions.tags_any ?? [],
    pinned: conditions.pinned === true,
    verified: conditions.verified === true,
    days: conditions.updated_within_days === undefined ? "" : String(conditions.updated_within_days),
    agent: conditions.agent ?? "",
  };
}

/** The conditions as the server stores them: tags sorted without repeats, keys in order. */
function stored(conditions: Record<string, unknown>): string {
  const body = Object.entries(conditions)
    .map(([k, v]) => [k, Array.isArray(v) ? [...new Set(v)].sort() : v] as const)
    .sort(([a], [b]) => (a < b ? -1 : 1));
  return JSON.stringify(body);
}

/** Whether two bodies select the same memories, as the server compares them: a save of the
 *  same conditions keeps the rule's revision. */
export function sameConditions(a: Record<string, unknown>, b: Record<string, unknown>): boolean {
  return stored(a) === stored(b);
}
