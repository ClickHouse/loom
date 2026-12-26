// A source's contract in words: its rung of the mode ladder and its capability words.
// Pure: no request, no view. A rung prints one way on every surface, held to
// sdk/testdata/rung_text_vectors.json beside the server's and the CLI's form.
import type { ContractView, LinkPatternView, QualificationView, RungView, WordView } from "../api/catalog";
import { listTimeTitle } from "./format";

/** A rung as the CLI and the server print it: "cache(900s)", "rolling(28)", or its name. */
export function rungText(rung: RungView): string {
  if (rung.name === "cache" && rung.ttl_s) return `cache(${rung.ttl_s}s)`;
  if (rung.name === "rolling" && rung.days) return `rolling(${rung.days})`;
  return rung.name;
}

/** A cache's time to live in whole hours, else whole minutes, else seconds. */
function ttlWords(s: number): string {
  if (s % 3600 === 0) return `${s / 3600} h`;
  if (s % 60 === 0) return `${s / 60} min`;
  return `${s} s`;
}

/** A rung in words: "cache (15 min)", "rolling (28 days)", "rolling (1 day)", or its name. */
export function rungWords(rung: RungView): string {
  if (rung.name === "cache" && rung.ttl_s) return `cache (${ttlWords(rung.ttl_s)})`;
  if (rung.name === "rolling" && rung.days) return `rolling (${rung.days} ${rung.days === 1 ? "day" : "days"})`;
  return rung.name;
}

/** A capability word's state: "proven <date>", "declared, not proven" or "—", then why it is
 *  unproven when the server says (to an admin alone). */
export function wordLine(view: WordView): string {
  const state = view.proven
    ? view.proven_at
      ? `proven ${listTimeTitle(view.proven_at)}`
      : "proven"
    : view.declared
      ? "declared, not proven"
      : "—";
  return view.reason ? `${state} (${view.reason})` : state;
}

/** The mode a source is read at, in words: its one data set's rung, "<n> data sets" for
 *  several, and "" when the server sends no contract or no data set. */
export function contractMode(contract: ContractView | null | undefined): string {
  const sets = contract?.data_sets ?? [];
  if (sets.length === 0) return "";
  if (sets.length === 1) return rungWords(sets[0].mode.computed);
  return `${sets.length} data sets`;
}

/** The rungs of the mode ladder, lowest first, in the server's order. */
export const RUNG_ORDER = ["none", "live", "cache", "rolling", "index"] as const;

/** The rung names an admin may choose under `ceiling`, lowest first: its own and every
 *  rung below it. A ceiling this dashboard does not know offers none. */
export function rungsUpTo(ceiling: string): string[] {
  return RUNG_ORDER.slice(0, (RUNG_ORDER as readonly string[]).indexOf(ceiling) + 1);
}

/** The amount a rolling or a cache choice carries, with the bounds the server's request
 *  checks. */
export const RUNG_AMOUNT: Readonly<Record<string, { label: string; min: number; max: number; unit: string }>> = {
  rolling: { label: "Days", min: 1, max: 3650, unit: "days" },
  cache: { label: "TTL (seconds)", min: 60, max: 86_400, unit: "seconds" },
};

/** The bounds of the amount a choice of `name` carries, with their help ("1 to 3650 days"),
 *  or null for a rung that carries none. A cache keeps a result no longer than the source's
 *  permission lag bound, `permissionsS`, which the server refuses past. */
export function rungAmount(
  name: string,
  permissionsS: number,
): { label: string; min: number; max: number; help: string } | null {
  if (!Object.hasOwn(RUNG_AMOUNT, name)) return null;
  const { label, min, max, unit } = RUNG_AMOUNT[name];
  const top = name === "cache" ? Math.min(max, permissionsS) : max;
  return { label, min, max: top, help: `${min} to ${top} ${unit}` };
}

/** An admin's choice as the server takes it: null for "Use computed"; rolling carries its
 *  days and cache its time to live, and any other rung neither. */
export function rungChoice(name: string, amount: number | null): RungView | null {
  if (name === "") return null;
  return {
    name,
    days: name === "rolling" ? amount : null,
    ttl_s: name === "cache" ? amount : null,
  };
}

/** A declared link pattern's fixture check: "Proven <time>", "Failed: <reason>" or
 *  "Declared, not proven". The server sends the reason to a namespace admin alone, so a
 *  check with none may have failed or not run yet. */
export function linkPatternLine(lp: LinkPatternView): string {
  if (lp.proven) return lp.proven_at ? `Proven ${listTimeTitle(lp.proven_at)}` : "Proven";
  return lp.reason ? `Failed: ${lp.reason}` : "Declared, not proven";
}

/** A qualification report in words, or "Not qualified yet" for none. */
export function qualificationLine(q: QualificationView | null | undefined): string {
  if (!q) return "Not qualified yet";
  const version = q.api_version ? `, API version ${q.api_version}` : "";
  return `Last qualified ${listTimeTitle(q.ran_at)} (${q.stage}${version})`;
}

/** Whether the source's own report landed between two reads: `after` holds a report that
 *  `before` did not. */
export function qualifyFinished(
  before: ContractView | null | undefined,
  after: ContractView | null | undefined,
): boolean {
  const ran = after?.qualification?.ran_at;
  return !!ran && ran !== before?.qualification?.ran_at;
}

/** Whether a report of the revision `digest` landed since its request: `after` shows that
 *  revision with a report that ran no earlier than the request it holds, and that `before`
 *  did not show. The server keeps a revision's last report through a request for another
 *  one, so a report older than the request is an earlier request's. A report of another
 *  digest, or no revision, never counts. */
export function revisionQualified(
  before: ContractView | null | undefined,
  after: ContractView | null | undefined,
  digest: string,
): boolean {
  const rev = after?.revision;
  if (rev?.spec_digest !== digest) return false;
  const ran = rev.qualification?.ran_at;
  if (!ran || Date.parse(ran) < Date.parse(rev.requested_at)) return false;
  const earlier = before?.revision?.spec_digest === digest ? before.revision.qualification?.ran_at : undefined;
  return ran !== earlier;
}

/** Why a revision cannot be approved yet, from the server's refusal code. */
export function revisionRefusalLine(code: string | undefined): string {
  switch (code) {
    case "revision_unqualified":
      return "Not approvable yet: Qualify has not passed under this digest.";
    case "link_pattern_failed":
      return "Not approvable: its link pattern failed the fixture check.";
    case "rung_unproven":
      return "Not approvable: it does not prove a word this source's modes rely on.";
    default:
      return `Not approvable: ${code || "no reason given"}.`;
  }
}

/** How often a wait for a report reads the source, and how long it waits: the CLI's. */
export const QUALIFY_POLL_MS = 10_000;
export const QUALIFY_WAIT_MS = 600_000;
