// The words of Health → Sources: a source's state, success age and bound, failed items and
// last probe, the totals, and a live registration's breaker and outcomes. A leg state and a
// reason are worded only by the generated coverage module, the one wording of coverage, read
// through `coverage.` so its STATE_WORDS (leg states) stays apart from this module's (source
// states). Pure: no request, no view.
import * as coverage from "./coverageWords";
import { fmtDuration } from "./duration";
import { fmtInt } from "./format";
import type { FailedCounts, ProbeStatus, SyncProbe } from "./knowledgeSources";

/** The synced sources' columns, in order. A later column shows a field none of these does. */
export const SYNCED_COLUMNS = [
  "Namespace",
  "Name",
  "Kind",
  "State",
  "Last synced",
  "First complete",
  "Progress",
  "Success age / bound",
  "Rate",
  "Failures",
  "Probe",
] as const;
/** The live sources' columns, in order. No in-flight count: each process holds its own. */
export const LIVE_COLUMNS = ["Namespace", "Name", "Engine", "Breaker", "Outcomes (24 h)"] as const;
/** The duplicate registrations' columns, in order; the last holds Consolidate…. */
export const DUPLICATE_COLUMNS = [
  "Namespace",
  "Name",
  "Kind",
  "Read",
  "Also registered",
  "Kept because",
  "",
] as const;

/** How a registration's copies are read, as the Duplicates table words it. */
export function accessWords(access: string): string {
  if (access === "namespace") return "Collection-wide";
  if (access === "mirrored") return "Per item";
  if (access === "observed") return "Observed";
  return access;
}

/** The other registrations of a duplicate's tenant: those the caller sees by path, then how
 *  many more are in namespaces it does not read. */
export function othersWords(others: { namespace: string; name: string }[], hidden: number): string {
  const named = others.map((o) => `${o.namespace}/${o.name}`);
  if (hidden) named.push(`${fmtInt(hidden)} more in namespaces you do not read`);
  return named.join(", ");
}

/** How current a source's copies are, as a read's coverage and the catalogue card judge it;
 *  `failed` only on a live registration's card. */
export const STATE_WORDS: Readonly<Record<string, string>> = {
  current: "Current",
  behind: "Behind",
  not_syncing: "Not syncing",
  paused: "Paused",
  unknown: "Unknown",
  failed: "Failed",
};

/** The states a source reads, in the order the State filter offers them; `failed` is a live
 *  registration's alone, which no source filter takes. */
export const SOURCE_STATES = ["current", "behind", "not_syncing", "paused", "unknown"] as const;

/** Characters of a last error shown before "Show all". */
export const DETAIL_CUT = 120;

// A code's words, or undefined when it has none; own keys only ("constructor" has none).
function own(words: Readonly<Record<string, string>>, code: string): string | undefined {
  return Object.hasOwn(words, code) ? words[code] : undefined;
}

/** A source state's words; a state a later server sends reads as its code. */
export function stateWords(state: string): string {
  return own(STATE_WORDS, state) ?? state;
}

const ABSENT = "—";

/** A source's success age against its bound, in the dashboard's one duration format:
 *  "2h 0m / 3h 0m". The age runs from its last successful pass, so a failing source ages;
 *  a side with no value reads as a dash, and a source with neither as one dash. */
export function freshnessCell(ageS: number | null, boundS: number | null): string {
  const bound = boundS != null && boundS > 0 ? fmtDuration(boundS * 1000) : ABSENT;
  if (ageS == null) return bound === ABSENT ? ABSENT : `${ABSENT} / ${bound}`;
  return `${ageS > 0 ? fmtDuration(ageS * 1000) : "0s"} / ${bound}`;
}

/** A source's failed items by class: "3 failed (item) · 12 failed (dependency) · 5 queued",
 *  each part only above 0; "none" when all are 0, and a dash with no counts (a source a
 *  worker syncs or whose copies are in a mirror, or before a turn that read its waits). */
export function failuresCell(counts: FailedCounts | null | undefined): string {
  if (!counts) return ABSENT;
  const parts = [];
  if (counts.item > 0) parts.push(`${fmtInt(counts.item)} failed (item)`);
  if (counts.dependency > 0) parts.push(`${fmtInt(counts.dependency)} failed (dependency)`);
  if (counts.queued > 0) parts.push(`${fmtInt(counts.queued)} queued`);
  return parts.length ? parts.join(" · ") : "none";
}

/** How a source's last probe ended. */
export const PROBE_WORDS: Readonly<Record<ProbeStatus, string>> = {
  ok: "Passed",
  failed: "Failed",
  timeout: "Timed out",
  unconfigured: "No probe for this kind",
  skipped: "Skipped",
};

/** Why a probe failed or was skipped. A timeout and a kind with no probe add nothing to their
 *  status's words, and a code a later server sends adds nothing. */
export const PROBE_REASON_WORDS: Readonly<Record<string, string>> = {
  credential_invalid: "stored credential does not open",
  credential_refused: "credential refused",
  unreachable: "unreachable",
  rate_limited: "rate limit reached",
  budget_unavailable: "rate limit could not be checked",
  upstream_disabled: "upstream API turned off",
  unknown_user: "a person it reads is unknown to the upstream",
};

// The probe statuses its failure count counts.
const COUNTED = new Set(["failed", "timeout"]);

/** A source's last probe: "Failed ×3: credential refused", "Skipped: rate limit could not be
 *  checked", with when it ended as `at`; a dash, with no time, before one. A status a later
 *  server sends reads as its code. */
export function probeCell(probe: SyncProbe | null | undefined): {
  words: string;
  at: string | null;
} {
  if (!probe) return { words: ABSENT, at: null };
  const status = own(PROBE_WORDS, probe.status) ?? probe.status;
  const counted =
    COUNTED.has(probe.status) && probe.failures > 1 ? `${status} ×${probe.failures}` : status;
  const reason = own(PROBE_REASON_WORDS, probe.reason);
  return { words: reason ? `${counted}: ${reason}` : counted, at: probe.at || null };
}

/** The sources a scope holds and how many of them are failing: "7 sources · 2 failing". */
export function totalsLine(totals: { sources: number; failing: number }): string {
  const noun = totals.sources === 1 ? "source" : "sources";
  return `${fmtInt(totals.sources)} ${noun} · ${fmtInt(totals.failing)} failing`;
}

/** A live outcome key, "<state>" or "<state>:<reason>", in the summary sentence's words: the
 *  state's words (a state with none, as searched, reads as its code), then the reason's in
 *  parentheses when it has words; an error code adds nothing. */
export function outcomeWord(key: string): string {
  const at = key.indexOf(":");
  const state = at < 0 ? key : key.slice(0, at);
  const reason = at < 0 ? "" : own(coverage.REASON_WORDS, key.slice(at + 1));
  const words = own(coverage.STATE_WORDS, state) ?? state;
  return reason ? `${words} (${reason})` : words;
}

// Outcomes by their words, counts summed over keys that read alike, the largest first and
// ties by words; only the keys `keep` keeps.
function ranked(
  outcomes: Readonly<Record<string, number>>,
  keep: (key: string) => boolean,
): [string, number][] {
  const summed = new Map<string, number>();
  for (const [key, n] of Object.entries(outcomes)) {
    if (n <= 0 || !keep(key)) continue;
    const words = outcomeWord(key);
    summed.set(words, (summed.get(words) ?? 0) + n);
  }
  return [...summed].sort(([a, m], [b, n]) => n - m || a.localeCompare(b));
}

/** The `top` largest outcomes: "searched 120 · unavailable (timed out) 4"; "none" with none. */
export function outcomeSummary(outcomes: Readonly<Record<string, number>>, top = 3): string {
  const shown = ranked(outcomes, () => true).slice(0, top);
  return shown.length ? shown.map(([words, n]) => `${words} ${n}`).join(" · ") : "none";
}

// The leg states of a failed call; a leg the open breaker refused is its effect, not a cause.
const FAILING = new Set(["unavailable", "rate_limited"]);
const BREAKER_OPEN = "unavailable:breaker_open";

/** Why a breaker opened, most likely: the largest failing outcome of the last day, worded;
 *  null with none. */
export function breakerReason(outcomes: Readonly<Record<string, number>>): string | null {
  const failed = ranked(
    outcomes,
    (key) => key !== BREAKER_OPEN && FAILING.has(key.split(":", 1)[0]),
  );
  return failed[0]?.[0] ?? null;
}

const BREAKER_WORDS: Readonly<Record<string, string>> = {
  closed: "Closed",
  half_open: "Half open",
};

/** A breaker's cell: "Closed", "Half open", or "Open: <its likeliest reason>" with the time
 *  it opened as `since`; a state a later server sends reads as its code. */
export function breakerCell(row: {
  breaker: string;
  opened_at: string | null;
  outcomes_24h: Readonly<Record<string, number>>;
}): { words: string; since: string | null } {
  if (row.breaker === "open") {
    const reason = breakerReason(row.outcomes_24h);
    return { words: reason ? `Open: ${reason}` : "Open", since: row.opened_at };
  }
  return { words: own(BREAKER_WORDS, row.breaker) ?? row.breaker, since: null };
}

/** How many live legs the org may run at once, the cap every live source shares. */
export function orgCapLine(cap: number): string {
  return `This org may run ${cap} live legs at once across the deployment.`;
}
