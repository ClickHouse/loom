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

/** The most links the server keeps of one memory (`_MAX_LINKS` in
 *  server/memory/app/code_links.py): a list that long can be cut. */
const LINKS_KEPT = 32;

/** The policy that leaves out a memory for any stale link, and so every one another does. */
export const RETIRE_STALE = "retire_stale";

/** Whether search leaves out a memory it would serve otherwise because of its code, as the
 *  server decides it (`code_change.hidden` in server/memory/domain/code_change.py): every link
 *  is missing, none was cut, and neither a person's hold nor the namespace's
 *  `code_change_policy` keeps it. Any policy but `flag` hides, "" (the default) too, and under
 *  `retire_stale` one changed, unresolved or missing link is enough. A mark
 *  somebody cleared counts as current. Also true in cases this page cannot tell, where search
 *  still serves the memory: a pending link, a shorter list that was cut, a server that does not
 *  keep links current, a private note or a taken-up hit beside another namespace's results, a
 *  search at another time. */
export function hiddenForCode(detail: MemoryDetail, policy = ""): boolean {
  const links = detail.code ?? [];
  const served = !detail.status || detail.status === "active" || detail.status === "conflicted";
  const held = detail.pinned || !!detail.lock_mode || detail.verification === "human";
  if (!served || held) return false;
  if (policy === RETIRE_STALE) return links.some((l) => STALE.includes(l.state) && !l.confirmed);
  return (
    policy !== "flag" &&
    links.length > 0 &&
    links.length < LINKS_KEPT &&
    links.every((l) => l.state === "missing" && !l.confirmed)
  );
}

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
