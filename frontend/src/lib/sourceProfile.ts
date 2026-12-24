// A source's link profile as `knowledge.source.inspect` answers it, and what a dry run or
// an apply of a change to it answers (docs/guides/source-profiles.md).
import { ApiError } from "./errors";
import { firstFieldError } from "./errorWords";
import { isRecord } from "./guards";

/** One rule of a profile's list key, or its container rule. The server checks every field:
 *  the editor reads only the name its kind gives the row, and the summary its kind words. */
export type ProfileRule = { id?: string } & Record<string, unknown>;

/** The stored profile with this server's defaults. A key a later server adds is kept as
 *  sent and never edited here. */
export interface SourceProfile {
  link_edges?: boolean;
  person_edges?: boolean;
  links?: ProfileRule[];
  trust?: ProfileRule[];
  /** Inline reference rules and `{default: id}` entries, run in this order. */
  extractors?: ProfileRule[];
  /** How an item's own container is read from its address; null for none. */
  container?: ProfileRule | null;
  /** Facet rules: typed field values read of each item, the first rule of a field with a
   *  value winning it. */
  facets?: ProfileRule[];
  /** Block rules: the machine blocks read of each item, a listed author's setting facets. */
  blocks?: ProfileRule[];
  /** Strip rules: the template text removed from each item before it is stored. */
  boilerplate?: ProfileRule[];
  /** Schemes whose link targets are never looked up: `legacy`, or a site as
   *  `https://<host>`, stored lower-cased and sorted. */
  unresolvable_schemes?: string[];
  /** A `github` source's backport rules, the first that matches a pull request deciding. */
  backports?: ProfileRule[];
  [key: string]: unknown;
}

/** The stored profile after an apply. */
export interface ProfileAnswer {
  profile_version: number;
  digest: string;
  /** False when the profile sent equals the stored one: nothing was written. */
  changed: boolean;
}

export interface PreviewLink {
  relation: string;
  from: string;
  to: string;
  basis: string;
  authority: "strong" | "lead";
  authority_rule?: string;
  asserter: string;
}

/** One match a reference extractor makes in a previewed item. */
export interface PreviewMatch {
  /** `<origin>/<id>@<version>`. */
  extractor: string;
  field: string;
  /** Its characters in the field: start, end. */
  span: [number, number];
  text: string;
  /** Up to 60 characters of the field before the match, and after it. */
  before: string;
  after: string;
  /** The first end the match asserted; "" when it asserted none. */
  address: string;
  /** accepted, or why nothing was asserted. */
  outcome: string;
}

/** One exact key a write under the previewed profile gives an item's chunks; the stored
 *  key is `<kind>:<value>`. */
export interface PreviewKey {
  kind: string;
  value: string;
  /** The match's characters in the stored text: start, end. */
  span: [number, number];
}

/** One facet value a change would give, take from or keep on a previewed item. */
export interface PreviewFacet {
  field: string;
  value: string;
  type: string;
  rule_id: string;
  change: "added" | "removed" | "unchanged";
}

/** One passage a change's strip rules would remove from a previewed item's stored text. */
export interface PreviewStrip {
  rule: string;
  start: number;
  end: number;
  chars: number;
  /** Its first 80 characters. */
  excerpt: string;
}

/** One machine block a change's block rules would read in a previewed item. */
export interface PreviewBlock {
  block: string;
  /** Who wrote it, case-folded; "" when no author is known. */
  author: string;
  state: "valid" | "invalid" | "malformed";
  /** Whether the rule lists its author: only such a block sets facets. */
  trusted: boolean;
  /** Why it is ignored; null or absent for a valid block. */
  reason?: string | null;
}

export interface PreviewItem {
  source_uri: string;
  title?: string;
  added: PreviewLink[];
  /** Links the item keeps with a new authority, trust entry or attributes. */
  changed: PreviewLink[];
  removed: PreviewLink[];
  unchanged: number;
  refused?: Record<string, number>;
  invalid?: Record<string, number>;
  dropped?: Record<string, number>;
  /** The extractors' matches, at most 10, and every candidate they found; null or absent
   *  when the profile runs no extractor. */
  matches?: PreviewMatch[] | null;
  matches_total?: number | null;
  /** The exact keys a write would give its chunks, one for each key output of a match, at
   *  most 20, and the count of those matches; null or absent when no extractor has a key
   *  output. */
  keys?: PreviewKey[] | null;
  keys_total?: number | null;
  /** Its facet values under the change, added and removed first, at most 50; null or
   *  absent when neither the stored profile nor the change has a facet rule. Its facet
   *  drops are in `dropped` as `facet:<rule id>:<reason>`. */
  facets?: PreviewFacet[] | null;
  /** What the change's strip rules would remove from its stored text, at most 20; null or
   *  absent when the change has no strip rule. */
  stripped?: PreviewStrip[] | null;
  /** The machine blocks the change's block rules read, at most 20; null or absent when it
   *  has no block rule. */
  blocks?: PreviewBlock[] | null;
  /** True when a strip rule that removed some of its text is gone or changed, so only a
   *  fetch makes it whole; null or absent when no strip rule removed any. */
  refetch?: boolean | null;
}

/** The rule ids one key of a change adds, removes and changes. */
export interface RuleChanges {
  added: string[];
  removed: string[];
  changed: string[];
}

/** What a change would do to a stable sample of the source's readable items; nothing is
 *  written. */
export interface ProfilePreview {
  /** The items read, at most 200. */
  sampled: number;
  /** The items with a change, a drop or a refusal, at most 50. */
  items: PreviewItem[];
  totals: Record<string, number>;
  rules: Record<string, RuleChanges>;
  /** An item, a link list, an item's keys, facets, strips or blocks were cut at their bound. */
  truncated: boolean;
  /** What the backfill an apply starts would re-derive: the source's stored items, 0 when
   *  no profile class changes or where the source's sync counts are not shown (a mirrored
   *  source), and the classes that do. Absent from an older server. */
  backfill?: { items: number; classes: string[] } | null;
}

/** The keys this editor changes, in the order it shows them. */
export const PROFILE_KEYS = [
  "link_edges",
  "person_edges",
  "links",
  "trust",
  "extractors",
  "container",
  "facets",
  "blocks",
  "boilerplate",
  "unresolvable_schemes",
  "backports",
] as const;
export type ProfileKey = (typeof PROFILE_KEYS)[number];

/** The same value as JSON with each object's keys sorted: two bodies that differ only in
 *  key order read as equal. */
export function canonicalJson(value: unknown): string {
  return JSON.stringify(sorted(value));
}

function sorted(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sorted);
  if (!isRecord(value)) return value;
  return Object.fromEntries(
    Object.keys(value)
      .sort()
      .map((k) => [k, sorted(value[k])]),
  );
}

/** The keys of `draft` whose value differs from `loaded`, among this editor's keys that the
 *  loaded profile holds: the body of a change, so a key left out keeps what is stored on
 *  any build. */
export function changedKeys(loaded: SourceProfile, draft: SourceProfile): Partial<SourceProfile> {
  const changed: Partial<SourceProfile> = {};
  for (const key of PROFILE_KEYS) {
    if (!(key in loaded)) continue;
    if (canonicalJson(draft[key]) !== canonicalJson(loaded[key])) Object.assign(changed, { [key]: draft[key] });
  }
  return changed;
}

/** The row of list `key` a refusal's `field` names (`profile.links[1].relation` → 1), or
 *  null when it names none of that list's rows. */
export function refusedRow(field: string, key: string): number | null {
  const prefix = `profile.${key}[`;
  if (!field.startsWith(prefix)) return null;
  const row = Number.parseInt(field.slice(prefix.length), 10);
  return Number.isInteger(row) && row >= 0 ? row : null;
}

/** Where a validation refusal points and what it says there: its `field` and message, or,
 *  for an input-model refusal whose first error is at a row of a profile list
 *  (`["profile", "backports", 0, "name"]`), that row's field as a refusal names one
 *  (`profile.backports[0].name`) and the error's message. Null for neither. */
export function profileRefusal(error: unknown): { field: string; message: string } | null {
  if (!(error instanceof ApiError)) return null;
  if (typeof error.detail.field === "string") return { field: error.detail.field, message: error.serverMessage };
  const first = firstFieldError(error);
  const [top, key, row, ...rest] = first?.loc ?? [];
  if (first === null || top !== "profile" || typeof key !== "string" || !Number.isInteger(row)) return null;
  const parts = rest.map((part) => `.${String(part)}`).join("");
  return { field: `profile.${key}[${String(row)}]${parts}`, message: first.msg };
}

/** The `<key>` of a 422 `extra_forbidden` at `["profile", <key>]`: a profile key the server
 *  that answered does not run yet. Null for any other failure. */
export function unservedProfileKey(error: unknown): string | null {
  if (!(error instanceof ApiError) || error.status !== 422) return null;
  const errors = Array.isArray(error.detail.errors) ? error.detail.errors : [];
  for (const e of errors) {
    if (!isRecord(e) || e.type !== "extra_forbidden" || !Array.isArray(e.loc)) continue;
    const [first, key, ...rest] = e.loc;
    if (first === "profile" && typeof key === "string" && rest.length === 0) return key;
  }
  return null;
}

/** Whether an inspect answer's `degraded` says the source's stored profile could not be
 *  read, which leaves `profile` out of it. */
export const profileUnread = (degraded: readonly string[] | null | undefined) =>
  !!degraded?.some((d) => /: profile_unread\b/.test(d));

/** What the editor shows for a profile key the server does not run. */
export const unservedKeyLine = (key: string) => `This server does not run profile.${key} yet`;
export const unservedKeyRetry = (key: string) =>
  `This server does not run profile.${key} yet; try again after the upgrade`;
