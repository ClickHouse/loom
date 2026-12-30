// The words of an extractor audit, shared by the Review queue's Link audits tab and a
// source's Content section, so neither loads the other's page.
import { fmtInt } from "./format";
import type { SourceExtractor } from "./knowledgeSources";

/** A share as a percentage with one decimal ("92.9%"), a whole one without ("100%"). */
export function pct(x: number): string {
  const v = Math.round(x * 1000) / 10;
  return `${Number.isInteger(v) ? v.toFixed(0) : v.toFixed(1)}%`;
}

/** "N more correct labels the samples you can read would need to pass". */
export const toPromote = (k: number) =>
  `${fmtInt(k)} more correct label${k === 1 ? "" : "s"} the samples you can read would need to pass`;

/** An extractor's audit in words, as the source list answers it to a namespace admin: how
 *  its links are read, and no count, which the Link audits screen gives over the samples
 *  the admin can read; null when the list answers none. */
export function auditWords(x: SourceExtractor): string | null {
  if (!x.serving) return null;
  return x.serving === "strong" ? "links are strong" : "links are leads";
}
