// How a vector threshold report, and the size of a vector index, are worded.
// server/knowledge/domain/vector_search_option.py holds the same two maps; both are tested
// against vectorBindingText.fixture.json, so a template changes in all three places.

import type { VectorBinding } from "../api";

/** What a report's `share` is a share of, by its binding. `{share}` and `{filtered}` are
 *  whole percents, `{method}` the serving method. */
export const BINDING_TEXT: Record<VectorBinding, string> = {
  vector_rows: "{share}% of the {method} row threshold",
  conflict_scan: "write-time conflict check p95 at {share}% of its 200 ms target",
  graph_memory: "{share}% of the organization's share of index memory",
  graph_parts: "{share}% of the index part budget",
  graph_rebuild: "graph rebuild at {share}% of its 22-hour bound",
  filtered_share: "{filtered}% of reads filtered, key-range or version-resolved, which the graph does not serve",
  below_minimum: "fewer rows than the graph minimum",
};

/** What a report with no recommended method says in its place, by the scope's kind. */
export const NO_RECOMMENDATION = {
  mirror: "No method to change: mirrored sources keep compressed scan in this release.",
  other: "No method this release serves would bring this scope below its threshold.",
} as const;

/** A share as a whole percent, halves rounded up, as the server rounds it. */
export function percent(share: number): number {
  return Math.floor(share * 100 + 0.5);
}

/** A byte count as the server and the command line print it: `1.3 GiB`. */
export function size(bytes: number): string {
  let value = bytes;
  for (const unit of ["B", "KiB", "MiB", "GiB"]) {
    if (value < 1024) return unit === "B" ? `${value} B` : `${value.toFixed(1)} ${unit}`;
    value /= 1024;
  }
  return `${value.toFixed(1)} TiB`;
}

/** What `share` is a share of, in `BINDING_TEXT`'s words. */
export function bindingText(binding: VectorBinding, share: number, method: string, filtered: number | null): string {
  return BINDING_TEXT[binding]
    .replace("{share}", String(percent(share)))
    .replace("{method}", method)
    .replace("{filtered}", String(percent(filtered ?? 0)));
}

/** The sentence a report of `scope` with no recommended method shows. */
export function noRecommendationText(scope: string): string {
  return scope === "mirror" ? NO_RECOMMENDATION.mirror : NO_RECOMMENDATION.other;
}
