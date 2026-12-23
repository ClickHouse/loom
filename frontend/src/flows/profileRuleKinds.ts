// The rule keys of a source's link profile the editor shows, one entry each: the template a
// new rule starts from, the name and one-line summary of a rule, and the rules "Add rule"
// offers beside the template. `ProfileRuleList` draws every entry with one control; a later
// key adds an entry here and no control.
import type { ExtractorDefault } from "../lib/knowledgeSources";
import type { ProfileRule } from "../lib/sourceProfile";

/** A rule "Add rule" adds as it is, with no dialog. */
export interface ProfileRulePreset {
  label: string;
  rule: ProfileRule;
}

export interface ProfileRuleKind {
  key: "links" | "trust" | "extractors" | "container";
  /** The list's heading. */
  label: string;
  /** What the list is for, under its heading. */
  caption: string;
  /** The rule a new one starts from. */
  template: ProfileRule;
  /** The row's name, which its menu and the dialog's title carry; "" when the rule names
   *  none, which the dialog refuses. */
  name(rule: ProfileRule): string;
  summary(rule: ProfileRule): string;
  /** The key holds one rule or null, not a list: its list shows at most one row. */
  single?: boolean;
  /** The presets "Add rule" offers for a list holding `rules`, given the defaults the
   *  server ships. A kind with this function opens a menu from "Add rule", even with no
   *  preset. */
  presets?(rules: readonly ProfileRule[], defaults: readonly ExtractorDefault[] | undefined): ProfileRulePreset[];
}

const text = (v: unknown): string => (typeof v === "string" ? v : "");
const byId = (rule: ProfileRule) => text(rule.id);
/** An extractor entry's id: an inline rule's, or the shipped rule's it names. */
const extractorId = (rule: ProfileRule) => text(rule.id) || text(rule.default);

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

/** `default rule` for a shipped rule; an inline rule's outputs, `link -> references,
 *  mention`. */
function extractorSummary(rule: ProfileRule): string {
  if (!text(rule.id) && text(rule.default)) return "default rule";
  const outputs = Array.isArray(rule.output) ? rule.output : [];
  return outputs
    .map((o: unknown) => {
      const out = (o ?? {}) as Record<string, unknown>;
      return text(out.relation) ? `${text(out.type)} -> ${text(out.relation)}` : text(out.type);
    })
    .join(", ");
}

/** One "Default <id> v<n>" per shipped rule the list does not name, by id or inline. */
function extractorPresets(
  rules: readonly ProfileRule[],
  defaults: readonly ExtractorDefault[] | undefined,
): ProfileRulePreset[] {
  const named = new Set(rules.map(extractorId));
  return (defaults ?? [])
    .filter((d) => !named.has(d.id))
    .map((d) => ({ label: `Default ${d.id} v${d.version}`, rule: { default: d.id } }));
}

export const PROFILE_RULE_KINDS: readonly ProfileRuleKind[] = [
  {
    key: "links",
    label: "Field rules",
    caption: "Metadata fields whose values are links to other items, people or entities.",
    template: { id: "fixed_by", field: "fixed_by", relation: "fixed_by", to: "address", template: "{value}" },
    name: byId,
    summary: linkSummary,
  },
  {
    key: "trust",
    label: "Trust",
    caption:
      "The origins whose links are strong. A field rule's link of a strong relation is strong too; any other link is a lead.",
    template: { id: "own_fields", field: "fixed_by" },
    name: byId,
    summary: trustSummary,
  },
  {
    key: "extractors",
    label: "Extractors",
    caption:
      "Patterns run over each item's title and body, in this order: a match links the item to the address it names, or to an entity it mentions.",
    template: {
      id: "ticket_refs",
      version: 1,
      pattern: "\\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\\b",
      address: { template: "https://tracker.example.com/{project}/{number}", context: "none" },
      output: [{ type: "link", relation: "references" }],
    },
    name: extractorId,
    summary: extractorSummary,
    presets: extractorPresets,
  },
  {
    key: "container",
    label: "Container",
    caption:
      "How an item's own container and number are read from its address, so a reference that names no container, such as #12, resolves in it.",
    template: {
      pattern: "^https://tracker\\.example\\.com/(?P<project>[A-Z]+)/(?P<number>[0-9]+)$",
      prefix: "https://tracker.example.com/{project}/",
    },
    name: () => "container",
    summary: (rule) => `${text(rule.pattern)} under ${text(rule.prefix)}`,
    single: true,
  },
];
