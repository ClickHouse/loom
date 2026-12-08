import type { ReportKind, ReportRow, ReportState } from "../api/reports";

// The words for a problem report's kind and state, in one module for every surface that
// shows a report.

export const KIND_LABEL: Record<ReportKind, string> = {
  missing: "Missing",
  incorrect: "Incorrect",
  outdated: "Outdated",
};

export const STATE_LABEL: Record<ReportState, string> = {
  open: "Open",
  taken: "Taken",
  needs_evidence: "Needs evidence",
  resolved: "Resolved",
  dismissed: "Dismissed",
};

/** How a state is drawn. A state is about attention, never about truth: what waits on the
 *  reporter warns, what waits on a maintainer is information, and a closed report is
 *  neutral, whichever way it closed. */
const STATE_TONE: Record<ReportState, "neutral" | "info" | "warning"> = {
  open: "info",
  taken: "info",
  needs_evidence: "warning",
  resolved: "neutral",
  dismissed: "neutral",
};

/** The states of a report that still waits on someone. */
export const OPEN_STATES: readonly ReportState[] = ["open", "taken", "needs_evidence"];

/** Why a control of an opened report is unavailable while a write to the report runs. */
export const WRITING = "Wait for the change that is being made.";
/** What an opened report says after an update found it at another version. */
export const CHANGED_ELSEWHERE = "This report changed elsewhere. Check it and try again.";

/** A value this build has no words for is shown as the server sends it. */
export const kindLabel = (kind: string) => (KIND_LABEL as Record<string, string>)[kind] ?? kind;
export const stateLabel = (state: string) => (STATE_LABEL as Record<string, string>)[state] ?? state;
export const stateTone = (state: string) =>
  (STATE_TONE as Record<string, "neutral" | "info" | "warning">)[state] ?? "neutral";

/** What stands where a report shows no item, or null when it shows one: the report has no
 *  target, or it is about a document whose address the server did not serve this caller. */
export function noItemWords(report: Pick<ReportRow, "target_kind" | "target_key">): string | null {
  if (!report.target_kind) return "No target";
  if (report.target_kind === "document" && !report.target_key) return "A document that is not shown to you";
  return null;
}
