/**
 * Answer a conversation for everyone in it: name who will read every answer
 * (`agent.withAudience`), check a private conversation's members before answering under a
 * group (`agent.audience.checkMembers`), pick the audience (`chooseAudience`), tell the
 * asker when sources were left out for the others (`askerNote`), and keep only the results
 * the audience may see before posting them (`within`, `postable`).
 *
 * A content read under an audience serves only what both the caller and the audience may
 * read, and echoes the audience; an answer without the echo was not narrowed, and the
 * transport throws `NotAppliedError` for it.
 *
 * Each hit of `search.query` (every section), `memory.search` and `knowledge.search`, and
 * each item of an MCP result's `_meta.ifc.items`, names who may read it in
 * `audience_label`. Read under an audience, a label the namespace's grants decide reads as
 * that audience as the request spelled it (`group:eng`, `user:alice@example.com`);
 * `public` may reach anyone and `internal` any member of the org. Every other label
 * (`members`, `personal`, `restricted:<namespace>`, `item_access`, `labelled`, `unknown`)
 * and a missing one, as from a server that labels no such hit, is within no audience. The
 * Python SDK's `loom.audience` runs the same rule.
 */

import type { Agent, Body } from "./agent.js";

/**
 * What a reply tells the person who asked when it left out sources they can read because
 * not everyone in the conversation can (`askerNote`).
 */
export const WITHHELD_FOR_AUDIENCE =
  "Some sources you can read were left out because not everyone here can read them. " +
  "Ask me in a direct message to include them.";
/** The longest `membershipCacheS`: someone who left the group stops counting within it. */
export const MAX_MEMBERSHIP_CACHE_S = 600;
/** The default `membershipCacheS`. */
export const DEFAULT_MEMBERSHIP_CACHE_S = 600;
// Cached answers one MembershipCheck keeps; past it the oldest goes first.
const CACHED_ANSWERS = 1024;
// The coverage states of a leg that searched less than it would have.
const NARROWED_LEG_STATES: ReadonlySet<unknown> = new Set(["skipped", "partial"]);
// The `search.query` sections whose hits carry a label, in answer order; a
// `knowledge.search` answer holds its live hits under `live` too.
const LABELLED_SECTIONS = ["memory", "knowledge", "conversations", "profile", "tracker", "catalog", "live"] as const;
// The lists of a section, or of a `memory.search` or `knowledge.search` answer, whose hits
// each carry a label: a memory answer's rows taken up from other namespaces and the
// caller's private notes, and a duplicate check's closest and nearest issues.
const HIT_LISTS = ["results", "taken_up_results", "private_results", "closest", "nearest"] as const;
// A live section's rows of live sources' operations, which carry no label: the section's
// label never stands for them.
const UNLABELLED_LIST = "op_results";
// The audiences that name who reads them: a label of the same spelling is within it.
const NAMED = ["group:", "user:"] as const;

/**
 * `identity.members_in` for a bot registered with audience groups (`agent.audience`).
 *
 * An answer is kept `membershipCacheS` seconds (0 to 600) for the exact set of persons
 * asked: a newcomer to the conversation changes the set, so it is asked again. A refused
 * or failed check is never kept.
 */
export class MembershipCheck {
  readonly membershipCacheS: number;
  readonly #agent: Agent;
  readonly #answers = new Map<string, { at: number; members: boolean }>();

  constructor(agent: Agent, opts: { membershipCacheS?: number } = {}) {
    const cacheS = opts.membershipCacheS ?? DEFAULT_MEMBERSHIP_CACHE_S;
    if (!(cacheS >= 0 && cacheS <= MAX_MEMBERSHIP_CACHE_S))
      throw new RangeError(`membershipCacheS is 0 to ${MAX_MEMBERSHIP_CACHE_S} seconds, got ${cacheS}`);
    this.#agent = agent;
    this.membershipCacheS = cacheS;
  }

  /**
   * Whether every one of `persons` (emails, Loom subjects or `user:<id>`) is a member of
   * `group` (`group:<id>`, one this bot is registered for). False when one is not, or names
   * no Loom identity. One check takes 1 to 1,000 persons: a larger conversation splits them
   * and is all in only when every part is. Throws the SDK's error for a refusal (`AuthError`
   * for a group the bot is not registered for), a list past the bound, a rate limit or an
   * unavailable server; the caller falls back to an open audience then (`chooseAudience`
   * with `membersOk: null`).
   */
  async checkMembers(group: string, persons: readonly string[]): Promise<boolean> {
    if (typeof persons === "string") throw new TypeError("checkMembers: persons is a list of persons, not one string");
    const asked = [...new Set(persons)];
    const key = JSON.stringify([group, [...asked].sort()]);
    const hit = this.#answers.get(key);
    // Aged on the monotonic clock: a wall clock stepped back keeps no answer longer.
    if (hit && performance.now() - hit.at < this.membershipCacheS * 1000) return hit.members;
    const askedAt = performance.now();
    const answer = await this.#agent.call("identity.members_in", {
      group,
      persons: asked,
    } as Body<"identity.members_in">);
    const members = answer.all_members === true;
    if (this.membershipCacheS > 0) this.#keep(key, askedAt, members);
    return members;
  }

  #keep(key: string, askedAt: number, members: boolean): void {
    this.#answers.delete(key);
    if (this.#answers.size >= CACHED_ANSWERS) {
      const fresh = askedAt - this.membershipCacheS * 1000;
      for (const [k, v] of this.#answers) if (v.at <= fresh) this.#answers.delete(k);
    }
    for (const k of this.#answers.keys()) {
      if (this.#answers.size < CACHED_ANSWERS) break;
      this.#answers.delete(k);
    }
    this.#answers.set(key, { at: askedAt, members });
  }
}

/**
 * The audience to answer a conversation under. A public conversation is answered for
 * `openPrincipal` (for example `everyone` inside the org) with no membership check; a
 * private one under `group` only when the check said every member is in it (`membersOk`
 * true). Otherwise, when a member is not (false) or the check failed (null), for
 * `openPrincipal` again. null: answer the asker alone, in private.
 */
export function chooseAudience(opts: {
  group: string;
  membersOk: boolean | null;
  openPrincipal: string | null;
  conversationPublic: boolean;
}): string | null {
  if (opts.conversationPublic) return opts.openPrincipal;
  if (opts.membersOk === true) return opts.group;
  return opts.openPrincipal;
}

function fields(x: unknown): Record<string, unknown> | undefined {
  return x !== null && typeof x === "object" && !Array.isArray(x) ? (x as Record<string, unknown>) : undefined;
}

/**
 * `WITHHELD_FOR_AUDIENCE` when the reply left out something the caller may read because of
 * its audience (its `coverage.withheld` counts `audience` or `label` items), or a leg of it
 * was skipped or partial for the audience; else null.
 */
export function askerNote(reply: unknown): string | null {
  const coverage = fields(fields(reply)?.coverage);
  if (!coverage) return null;
  const withheld = fields(coverage.withheld);
  if (withheld && ["audience", "label"].some((k) => typeof withheld[k] === "number" && (withheld[k] as number) > 0))
    return WITHHELD_FOR_AUDIENCE;
  const legs = Array.isArray(coverage.legs) ? coverage.legs : [];
  for (const leg of legs.map(fields))
    if (leg && NARROWED_LEG_STATES.has(leg.state) && leg.reason === "audience") return WITHHELD_FOR_AUDIENCE;
  return null;
}

/** What a reply's coverage tells the person who asked (`agent.coverage`). */
export const coverage = { askerNote } as const;

/** The hits an audience may see (`kept`) and the rest (`refused`), each in answer order. */
export interface Postable<T = unknown> {
  kept: T[];
  refused: T[];
}

function named(value: string): boolean {
  return NAMED.some((prefix) => value.startsWith(prefix));
}

/** `audience` trimmed and lower-cased; throws a RangeError for one that names no audience. */
function audienceOf(audience: string): string {
  const a = typeof audience === "string" ? audience.trim().toLowerCase() : "";
  if (a === "public" || a === "everyone" || (named(a) && a.slice(a.indexOf(":") + 1) !== "")) return a;
  throw new RangeError("the audience is public, everyone, group:<id> or user:<person>");
}

/**
 * Whether an item labelled `label` may be shown to `audience` (`public`, `everyone`,
 * `group:<id>` or `user:<address or handle>`, as the request sent it). `public` is within
 * every audience, `internal` within every one but `public`, and a `group:` or `user:`
 * label only within that same audience, both compared trimmed and lower-cased. Any other
 * label, and a missing one, is within none. Throws a RangeError for an `audience` of no
 * such form.
 */
export function within(label: string | null | undefined, audience: string): boolean {
  const a = audienceOf(audience);
  const lab = typeof label === "string" ? label.trim().toLowerCase() : "";
  if (lab === "public") return true;
  if (lab === "internal") return a !== "public";
  return named(lab) && lab === a;
}

function hitsOf(section: Record<string, unknown>, key: string): unknown[] {
  const hits = section[key];
  return Array.isArray(hits) ? hits : [];
}

/**
 * Each hit of `results` with its label. A hit that names none reads its section's (the
 * label an MCP reply states once for every hit of a section), but a row of a live source's
 * operation, which no section's label stands for.
 */
function* labelled(results: unknown): Generator<[unknown, unknown]> {
  if (Array.isArray(results)) {
    for (const hit of results) yield [hit, fields(hit)?.audience_label];
    return;
  }
  const answer = fields(results);
  if (answer === undefined) return;
  // A memory.search or knowledge.search answer holds its hits at the top, beside its
  // sections; a search.query answer holds them in its sections alone.
  for (const section of [answer, ...LABELLED_SECTIONS.map((name) => fields(answer[name]))]) {
    if (section === undefined) continue;
    if ("rows" in section) throw new TypeError("postable reads hits as objects: ask without format: table");
    const shared = section.audience_label;
    for (const key of HIT_LISTS)
      for (const hit of hitsOf(section, key)) yield [hit, fields(hit)?.audience_label || shared];
    for (const hit of hitsOf(section, UNLABELLED_LIST)) yield [hit, fields(hit)?.audience_label];
  }
}

/**
 * Split hits by `within(label, audience)`. `results` is a `search.query`, `memory.search`
 * or `knowledge.search` answer (the hits of every section and list, a section's label
 * standing for a hit that names none), or a list of hits or of `_meta.ifc.items`. Throws a
 * RangeError for an `audience` `within` refuses, and a TypeError for an answer asked with
 * `format: "table"`, whose hits are rows.
 */
export function postable<T = unknown>(results: unknown, audience: string): Postable<T> {
  audienceOf(audience);
  const out: Postable<T> = { kept: [], refused: [] };
  for (const [hit, label] of labelled(results)) {
    (within(typeof label === "string" ? label : undefined, audience) ? out.kept : out.refused).push(hit as T);
  }
  return out;
}
