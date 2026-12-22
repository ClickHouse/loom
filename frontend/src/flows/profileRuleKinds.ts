// The list keys of a source's link profile the editor shows, one entry each: the template a
// new rule starts from and the one-line summary of a rule. `ProfileRuleList` draws every
// entry with one control; a later key adds an entry here and no control.
import type { ProfileRule } from "../lib/sourceProfile";

export interface ProfileRuleKind {
  key: "links" | "trust";
  /** The list's heading. */
  label: string;
  /** What the list is for, under its heading. */
  caption: string;
  /** The rule a new one starts from, by kind. With more than one kind, "Add rule" is a menu
   *  of them. */
  templates: Readonly<Record<string, ProfileRule>>;
  summary(rule: ProfileRule): string;
}

const text = (v: unknown): string => (typeof v === "string" ? v : "");

/** `fixed_by -> fixed_by (address)`, with `reversed` for a rule whose links point back. */
function linkSummary(rule: ProfileRule): string {
  const to = text(rule.to) || "address";
  const line = `${text(rule.field)} -> ${text(rule.relation)} (${to})`;
  return rule.reverse === true ? `${line}, reversed` : line;
}

const TRUST_PARTS = ["rule", "field", "container", "author"] as const;

/** The parts a trust entry sets, in their order: `rule closing_refs, author alice`. */
function trustSummary(rule: ProfileRule): string {
  return TRUST_PARTS.filter((part) => text(rule[part]))
    .map((part) => `${part} ${text(rule[part])}`)
    .join(", ");
}

export const PROFILE_RULE_KINDS: readonly ProfileRuleKind[] = [
  {
    key: "links",
    label: "Field rules",
    caption: "Metadata fields whose values are links to other items, people or entities.",
    templates: {
      field: { id: "fixed_by", field: "fixed_by", relation: "fixed_by", to: "address", template: "{value}" },
    },
    summary: linkSummary,
  },
  {
    key: "trust",
    label: "Trust",
    caption: "The origins whose links are strong; any other link is a lead.",
    templates: { entry: { id: "own_fields", field: "fixed_by" } },
    summary: trustSummary,
  },
];
