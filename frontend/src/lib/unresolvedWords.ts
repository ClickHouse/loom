// The words of a source's Unresolved references: its report of the links its items assert
// whose target the reader cannot read.
import { fmtInt } from "./format";
import type { UnresolvedReport } from "./knowledgeSources";

export const UNRESOLVED_HEADING = "Unresolved references";
export const LOADING = "Loading unresolved references";

const links = (n: number) => `${fmtInt(n)} ${n === 1 ? "link" : "links"}`;

/** "5 unresolved of 35 links": the links the check has seen. */
export const unresolvedSummary = (r: UnresolvedReport) => `${fmtInt(r.unresolved)} unresolved of ${links(r.links)}`;

export const apartLine = (n: number) =>
  n === 1
    ? "1 points to a scheme declared unresolvable and is counted apart."
    : `${fmtInt(n)} point to schemes declared unresolvable and are counted apart.`;

export const CHECKED = "Checked";
/** While the first walk of the namespace's links runs: what it has not reached is in no
 *  count, so no count is a result yet. */
export const STILL_CHECKING = "Still checking links: a link not checked yet is in no count.";
export const OUT_OF_REACH_NOTE = "A target you cannot read counts as unresolved and is never named.";
export const GROUPS_CAPTION = "Unresolved references by relation, scheme and container";
/** In place of an empty scheme or container: the target addresses have none. */
export const NO_SCHEME = "(no scheme)";
export const NO_CONTAINER = "(no container)";
export const TRUNCATED_LINE = "Only the largest groups are listed.";
export const NO_LINKS = "No checked links.";

/** Only for a checked source with 0 unresolved. With links counted apart it says "other",
 *  so it never contradicts `apartLine`. */
export const allResolve = (r: UnresolvedReport) =>
  r.unresolvable > 0 ? "Every other checked link resolves." : "Every checked link resolves.";

export const RELOAD = "Reload";
export const ADMIN_ONLY = "Only a namespace admin sees unresolved references.";
export const NOT_REPORTED =
  "Loom checks links only for a source that every reader of the namespace reads, so this source has no report.";
export const GONE = "This source is no longer listed.";
/** What `notSupportedLine` names when the server did not apply the report. */
export const THE_REPORT = "the unresolved report";
