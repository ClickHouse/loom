/**
 * Answer a conversation for everyone in it: name who will read every answer
 * (`agent.withAudience`), check a private conversation's members before answering under a
 * group (`agent.audience.checkMembers`), pick the audience (`chooseAudience`), and tell the
 * asker when sources were left out for the others (`askerNote`).
 *
 * A content read under an audience serves only what both the caller and the audience may
 * read, and echoes the audience; an answer without the echo was not narrowed, and the
 * transport throws `NotAppliedError` for it.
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
