// How a vector threshold report, and the size of a vector index, are worded.
// server/knowledge/domain/vector_search_option.py holds the same two maps; both are tested
// against vectorBindingText.fixture.json, so a template changes in all three places.

import type { VectorBinding, VectorGraphRefusal, VectorIvfRefusal, VectorPendingBuild } from "../api";

/** What a report's `share` is a share of, by its binding. `{share}` and `{filtered}` are
 *  whole percents, `{method}` the serving method. */
export const BINDING_TEXT: Record<VectorBinding, string> = {
  vector_rows: "{share}% of the {method} row threshold",
  ivf_clusters: "{share}% of the 32,768-cluster cap",
  conflict_scan: "write-time conflict check p95 at {share}% of its 200 ms target",
  graph_memory: "{share}% of the organization's share of index memory",
  graph_parts: "{share}% of the index part budget",
  graph_rebuild: "graph rebuild at {share}% of its 22-hour bound",
  filtered_share: "{filtered}% of reads filtered, key-range or version-resolved, which the graph does not serve",
  below_minimum: "fewer rows than the graph minimum",
};

/** What a report with no recommended method says in its place: a mirror's, else the phase
 *  of the graph set for the scope that serves nothing yet, else the step an `ivf` that would
 *  help waits for while a graph is in place, else why a graph that would help is refused
 *  now, else the last. */
export const NO_RECOMMENDATION = {
  mirror: "No method to change: mirrored sources keep compressed scan in this release.",
  queued: "No method to change: the graph set for this scope waits to be built, and searches scan until it is ready.",
  building: "No method to change: the graph set for this scope is building, and searches scan until it is ready.",
  held: "No method to change: the build of the graph set for this scope is held, and searches scan until it is ready.",
  indexes_off:
    "No method to change: a graph would bring this scope below its threshold, but vector indexes are turned off for this deployment while vector_index_memory_budget_bytes is 0.",
  fleet_upgrading:
    "No method to change now: a graph would bring this scope below its threshold, but graphs are refused until every server runs this release.",
  clickhouse_release:
    "No method to change now: a graph would bring this scope below its threshold, but graphs are refused while a ClickHouse replica is below Loom's floor or its version cannot be read.",
  memory_budget:
    "No method to change now: a graph would bring this scope below its threshold, but it would pass the vector index memory budget or the organization's share of it.",
  graph_in_place:
    "No method to change in one step: ivf would bring this scope below its threshold, but it cannot be set while the scope's graph is in place. Set brute_force, which drops the graph, then ivf a few minutes later.",
  graph_dropping:
    "No method to change yet: ivf would bring this scope below its threshold, and it can be set once the index worker has dropped the scope's graph, a few minutes after the scan method was set.",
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

/** The sentence a report of `scope` with no recommended method shows, whose graph set
 *  and still to serve is in phase `pendingBuild`, and whose graph or `ivf` that would help
 *  is refused for `graphRefused` or `ivfRefused`. The step `ivf` waits for comes before a
 *  graph's refusal: the admin can take it. */
export function noRecommendationText(
  scope: string,
  pendingBuild?: VectorPendingBuild | null,
  graphRefused?: VectorGraphRefusal | null,
  ivfRefused?: VectorIvfRefusal | null,
): string {
  if (scope === "mirror") return NO_RECOMMENDATION.mirror;
  return NO_RECOMMENDATION[pendingBuild ?? ivfRefused ?? graphRefused ?? "other"];
}
