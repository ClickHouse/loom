// The words of an extractor audit, shared by the Review queue's Link audits tab and a
// source's Content section, so neither loads the other's page.
import { fmtInt } from "./format";
import type { SourceExtractor } from "./knowledgeSources";

/** A share as a percentage with one decimal ("92.9%"), a whole one without ("100%"). */
export function pct(x: number): string {
  const v = Math.round(x * 1000) / 10;
  return `${Number.isInteger(v) ? v.toFixed(0) : v.toFixed(1)}%`;
}

/** "N more correct labels to promote". */
export const toPromote = (k: number) => `${fmtInt(k)} more correct label${k === 1 ? "" : "s"} to promote`;

/** An extractor's audit in words, as the source list answers it to a namespace admin: how
 *  its links are read, its labels, the lower bound of their precision and the correct
 *  labels that would promote it; null when the list answers none. */
export function auditWords(x: SourceExtractor): string | null {
  if (!x.serving) return null;
  const parts = [x.serving === "strong" ? "links are strong" : "links are leads"];
  parts.push(`${fmtInt(x.labels ?? 0)} label${x.labels === 1 ? "" : "s"}`);
  if (x.lower_bound != null) parts.push(`precision at least ${pct(x.lower_bound)}`);
  if (x.serving === "lead" && x.labels_to_promote != null) parts.push(toPromote(x.labels_to_promote));
  return parts.join(", ");
}
