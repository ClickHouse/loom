// How the dashboard words the state of the code a memory is linked to: the badge on a memory
// card, and the drawer's code mark and Linked code list.
import type { BadgeState } from "@clickhouse/click-ui/Badge";
import type { CodeLink, MemoryDetail } from "../api";

export interface CodeBadge {
  text: string;
  state: BadgeState;
}

export const CODE_STATE: Record<CodeLink["state"], CodeBadge> = {
  fresh: { text: "Current", state: "neutral" },
  moved: { text: "Moved", state: "info" },
  changed: { text: "Code changed", state: "warning" },
  unresolved: { text: "Possibly renamed", state: "warning" },
  missing: { text: "Code removed", state: "danger" },
};

/** The states of code that is not what the memory was written against, the worst last. */
const STALE: readonly CodeLink["state"][] = ["changed", "unresolved", "missing"];

/** A memory card's badge for its worst code state. Null for code that is current or only
 *  moved, for a memory with no linked code, and for a word this page does not know. */
export function codeBadge(state: string | undefined): CodeBadge | null {
  const stale = STALE.find((s) => s === state);
  return stale ? CODE_STATE[stale] : null;
}

/** The drawer's line for the marks on a memory's code that nobody cleared, with names in
 *  backticks: its worst linked code and how many more, or the server's sentence about code
 *  that the linked code relies on. Null when no mark stands. */
export function codeMark(detail: MemoryDetail): string | null {
  const marked = (detail.code ?? []).filter((l) => !l.confirmed && STALE.includes(l.state));
  if (marked.length === 0) return detail.dependencies_note || null;
  const worst = marked.reduce((a, b) => (STALE.indexOf(b.state) > STALE.indexOf(a.state) ? b : a));
  const where = worst.symbol ? `\`${worst.symbol}\` in \`${worst.path}\`` : `\`${worst.path}\``;
  const commit = worst.changed_since ? `, commit ${worst.changed_since.slice(0, 7)}` : "";
  const more = marked.length > 1 ? `, and ${marked.length - 1} more under Linked code` : "";
  return `${CODE_STATE[worst.state].text}: ${where}${commit}${more}.`;
}
