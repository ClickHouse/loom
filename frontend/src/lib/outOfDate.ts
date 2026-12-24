// How the dashboard words out-of-date memories: a memory that names a PR or issue as
// unfinished when it has since merged or closed, and a memory past the recheck time its
// writer set. The Memory inspector's Events and Recheck rows and their Still true action,
// and the Memories page's "Out of date" chip and its tooltip.
import type { MemoryDetail } from "../api";
import type { EventCoverage, MemoryHealth } from "../api/maintenance";
import { parseChTime } from "./chTime";
import { codeMark } from "./codeState";
import { eventPhrase, utcDate } from "./eventPhrase";
import { andList } from "./format";
import { actorName } from "./grantSubject";

// ===== The Memory inspector =====

export const STILL_TRUE_TITLE = "Mark as still true, signed as you?";
/** Still true where sign-in is off and no single user exists (a container stack): a
 *  verify there must name an actor, which only the agent's keep does. */
export const NO_PERSON_HERE =
  "Sign-in is off on this deployment, so no one attests here as a person. Ask your coding agent to mark it still true.";
export const PERSON_ONLY = "Still true is a person's attestation, and this session is a service account.";

/** The Events row's lines: one per event that makes the memory out of date, and, when the
 *  memory's current attestation is older than such an event, who verified it and when, so
 *  "Verified by" in the drawer and "Out of date" here do not read as a contradiction. */
export function outOfDateLines(detail: MemoryDetail): { events: string[]; verifiedBefore: string | null } {
  const marking = (detail.events ?? []).filter((e) => e.marks);
  const events = marking.map((e) => `Out of date: ${eventPhrase(e)}, after this memory was written`);
  const attested = detail.verification === "human" || detail.verification === "process";
  const verifiedAt = attested ? parseChTime(detail.verified_at) : null;
  let verifiedBefore: string | null = null;
  if (verifiedAt && marking.some((e) => (parseChTime(e.at)?.getTime() ?? 0) > verifiedAt.getTime()))
    verifiedBefore = `Verified by ${actorName(detail.verified_by ?? "")} on ${utcDate(verifiedAt)}, before this event.`;
  return { events, verifiedBefore };
}

/** The Recheck row's line, or null for a memory that is not due: a memory past the
 *  recheck time its writer set is still served, and asks to be checked at its source. */
export function recheckLine(detail: MemoryDetail): string | null {
  if (!detail.recheck_due) return null;
  const at = parseChTime(detail.recheck_at);
  const since = at ? ` since ${utcDate(at)}` : "";
  return `Due for a recheck${since}: check it at its source, then mark it still true or edit it.`;
}

/** The marks that stand on a memory and that Still true clears. */
export interface StandingMarks {
  /** A PR or issue it calls unfinished merged or closed. */
  event: boolean;
  /** Its linked code changed, or code that its linked code relies on did. */
  code: boolean;
  /** It names something a decision was about that was replaced or set aside since. */
  replaced: boolean;
  /** The recheck time its writer set passed: an attestation confirms it, so it moves on
   *  or goes. */
  recheck: boolean;
}

export function standingMarks(detail: MemoryDetail): StandingMarks {
  return {
    event: outOfDateLines(detail).events.length > 0,
    code: codeMark(detail) !== null,
    replaced: (detail.names_replaced ?? []).length > 0,
    recheck: !!detail.recheck_due,
  };
}

/** The Still true confirm's message for a memory with a mark. `writer` is the actor of the
 *  memory's current version and `attester` the actor the attestation records. The second
 *  sentence follows the server's rule for "verified by another person" (a person's
 *  attestation whose actor is not the writer's), so the signer knows the memory will pass
 *  that filter. A memory only past its recheck time is signed as checked now. */
export function stillTrueMessage(writer: string, attester: string, marks: StandingMarks): string {
  const against = [
    marks.event && "after the event",
    marks.code && "against the code as it is now",
    marks.replaced && "after the decision it names something from was replaced or set aside",
  ].filter((said) => said !== false);
  const signs = `This signs the memory as checked by you ${against.length > 0 ? andList(against) : "now"}.`;
  if (!writer) return `${signs} Because no writer is recorded on it, it will count as verified by another person.`;
  if (writer !== attester)
    return `${signs} Because ${actorName(writer)} wrote it, it will count as verified by another person.`;
  return signs;
}

/** What Still true cleared, one clause each, for its done line: "the out-of-date label and
 *  the code mark are cleared", then "it is no longer due for a recheck"; none when no mark
 *  stood. */
export function clearedMarks(marks: StandingMarks): string[] {
  const cleared = [
    marks.event && "the out-of-date label",
    marks.code && "the code mark",
    marks.replaced && "the note about a replaced decision",
  ].filter((said) => said !== false);
  return [
    ...(cleared.length > 0 ? [`${andList(cleared)} ${cleared.length > 1 ? "are" : "is"} cleared`] : []),
    ...(marks.recheck ? ["it is no longer due for a recheck"] : []),
  ];
}

/** Clauses as one list: "a", "a, and b", "a, b, and c". */
export function clauseList(clauses: string[]): string {
  return clauses.length < 2 ? (clauses[0] ?? "") : `${clauses.slice(0, -1).join(", ")}, and ${clauses.at(-1)}`;
}

/** Still true's done line on a memory that rests on no changed upstream: "Marked still
 *  true; the code mark is cleared, and it is no longer due for a recheck."; "Marked still
 *  true." when it cleared nothing. */
export const stillTrueDoneLine = (cleared: string[]) =>
  cleared.length > 0 ? `Marked still true; ${clauseList(cleared)}.` : "Marked still true.";

// ===== The Memories page's chip =====

const LABEL = "Out of date";
export const OUT_OF_DATE_UNREAD = "Out of date — could not be read; try again";
export const NO_EVENT_REFS = "No memory here names a PR or issue in a repository you may read";
/** The coverage lines a tooltip shows before "+k more". */
const TIP_LINES = 3;

/** The fix as the dashboard words it: the operator's setting, Add repository for a
 *  repository that is not indexed, or the server's action. Never an operation name. */
function dashboardFix(coverage: EventCoverage): string {
  if (coverage.setting) return `the Loom operator sets ${coverage.setting}`;
  if (coverage.cause === "repo_not_indexed") {
    const what = coverage.repo || coverage.repo_tag ? "it" : "one";
    return `add ${what} with Add repository on the Code page`;
  }
  return coverage.action;
}

/** One repository whose coverage is not on: "partial for github.com/o/r (merged PRs only):
 *  no GitHub token (the Loom operator sets …)". */
export function coverageLine(coverage: EventCoverage): string {
  const repo = coverage.repo || coverage.repo_tag;
  const where = repo ? ` for ${repo}` : "";
  const partial = coverage.state === "partial";
  const word = partial ? "partial" : "unavailable";
  return `${word}${where}${partial ? " (merged PRs only)" : ""}: ${coverage.reason} (${dashboardFix(coverage)})`;
}

/** The repositories whose out-of-date checks are off, then those that are partial, each
 *  in the server's order: three lines, then "+k more". Empty when every one is on. */
export function coverageTip(coverage: EventCoverage[]): string[] {
  const gaps = [...coverage.filter((c) => c.state === "off"), ...coverage.filter((c) => c.state === "partial")];
  const lines = gaps.slice(0, TIP_LINES).map(coverageLine);
  if (gaps.length > TIP_LINES) lines.push(`+${gaps.length - TIP_LINES} more`);
  return lines;
}

/** What the chip shows. */
export interface OutOfDateChipView {
  /** "Out of date (3+) · partial"; no count where it could not be trusted. */
  label: string;
  /** The chip cannot be pressed: its tooltip says why. */
  disabled: boolean;
  /** The tooltip's lines: why a disabled chip cannot be pressed, or the repositories an
   *  enabled chip's count does not fully cover. */
  tip: string[];
}

/** The chip for a `memory.health` answer with `events_only`, or null when the read failed.
 *  A count shows only when it covers every repository the memories name, or with marks
 *  found, beside "· partial": "(0)" never stands for checks that did not run. */
export function outOfDateChip(health: MemoryHealth | null): OutOfDateChipView {
  const unread = !health || (health.degraded ?? []).some((d) => d.startsWith("memory.health: events_unread"));
  if (unread) return { label: LABEL, disabled: true, tip: [OUT_OF_DATE_UNREAD] };
  // A server a release behind ignores `events_only` and answers with no event fields: no
  // coverage, so the chip says no memory names a PR or issue rather than "(0)".
  const staleness: Partial<MemoryHealth["staleness"]> = health.staleness ?? {};
  const coverage = staleness.event_coverage ?? [];
  if (coverage.length === 0) return { label: LABEL, disabled: true, tip: [NO_EVENT_REFS] };
  const flagged = staleness.event_flagged ?? 0;
  const gaps = coverageTip(coverage);
  if (flagged === 0 && gaps.length > 0) return { label: LABEL, disabled: true, tip: gaps };
  const count = `${flagged.toLocaleString()}${staleness.event_flagged_lower_bound ? "+" : ""}`;
  const partial = gaps.length > 0 ? " · partial" : "";
  return { label: `${LABEL} (${count})${partial}`, disabled: false, tip: gaps };
}
