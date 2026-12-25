// How a vector threshold report, and the size of a vector index, are worded.
// server/knowledge/domain/vector_search_option.py holds the same two maps; both are tested
// against vectorBindingText.fixture.json, so a template changes in all three places. The
// phase words, and the sentence said beside a phase, are the command line's too
// (server/cli/knowledge_vector_search.py), tested against vectorPhase.fixture.json. The
// method, class and scope names are the dashboard's.

import type {
  VectorBinding,
  VectorClass,
  VectorGraphRefusal,
  VectorMethodId,
  VectorPendingBuild,
  VectorSearchMethod,
  VectorSearchStatus,
} from "../api";
import { isCollectionName } from "./namespace";
import type { View } from "./state";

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

/** What a report with no recommended method says in its place: a mirror's, else the phase
 *  of the graph set for the scope that serves nothing yet, else why a graph that would help
 *  is refused now, else the last. */
export const NO_RECOMMENDATION = {
  mirror: "No method to change: mirrored sources keep compressed scan in this release.",
  queued: "No method to change: the graph set for this scope waits to be built, and searches scan until it is ready.",
  building: "No method to change: the graph set for this scope is building, and searches scan until it is ready.",
  held: "No method to change: the build of the graph set for this scope is held, and searches scan until it is ready.",
  fleet_upgrading:
    "No method to change now: a graph would bring this scope below its threshold, but graphs are refused until every server runs this release.",
  clickhouse_release:
    "No method to change now: a graph would bring this scope below its threshold, but graphs are refused while a ClickHouse replica is below Loom's floor or its version cannot be read.",
  below_minimum:
    "No method to change now: a graph would bring this scope below its threshold, but one is refused while the namespace has fewer live chunks than the graph minimum.",
  chunk_retention:
    "No method to change: a graph would bring this scope below its threshold, but one is refused under a chunk retention, since the index table has no expiry.",
  other: "No method this release serves would bring this scope below its threshold.",
} as const;

/** Each method's name. */
export const METHOD_LABEL: Record<VectorMethodId, string> = {
  exact: "Exact scan",
  codes_first: "Compressed scan",
  hnsw: "Graph index (HNSW)",
  ivf: "Clusters (IVF)",
};

/** The name a sentence gives a method, so "Serving" never repeats what the label says. */
export const METHOD_SHORT: Record<VectorMethodId, string> = {
  exact: "exact scan",
  codes_first: "compressed scan",
  hnsw: "HNSW",
  ivf: "IVF",
};

/** Each vector class's name. */
export const CLASS_LABEL: Record<VectorClass, string> = {
  documents: "Documents",
  memory: "Memory",
  code: "Code",
  conversations: "Conversations",
  entities: "Entities",
  tracker: "Tracker",
  other: "Other",
};

/** A namespace's stored document method by name. `brute_force` scans every chunk, of the
 *  compressed codes or the exact vectors as the deployment's column holds them, which the
 *  status does not say, so its name claims neither. */
export const DOCUMENT_METHOD_LABEL: Record<VectorSearchMethod, string> = {
  brute_force: "Scan",
  hnsw: METHOD_LABEL.hnsw,
};

/** The method searches that set only their query use now, in a sentence's words: the
 *  graph once it serves them, else the scan, named as the threshold watch last found it
 *  where it found a scan. */
export function servingText(status: Pick<VectorSearchStatus, "method" | "serving" | "evaluated_method">): string {
  if (status.method === "hnsw" && status.serving) return METHOD_SHORT.hnsw;
  const seen = status.evaluated_method;
  return seen === "exact" || seen === "codes_first" ? METHOD_SHORT[seen] : "the scan";
}

/** Where a scope's index stands: ready (a scan always is), waiting for a build slot,
 *  building, held for room in the memory budget, failed, built and loading on the
 *  ClickHouse replicas, or turned off for the deployment. */
export type Phase = "ready" | "queued" | "building" | "held" | "failed" | "warming" | "off";

/** One word per phase. */
export const PHASE_TEXT: Record<Phase, string> = {
  ready: "Ready",
  queued: "Waiting for a build slot",
  building: "Building",
  held: "Held",
  failed: "Build failed",
  warming: "Loading on replicas",
  off: "Turned off",
};

/** The phase of a namespace's document index, from its method, its state and the reason a
 *  search does not read it. An `hnsw` namespace reads `off` only while the deployment
 *  turns indexes off. */
export function phaseOf(status: Pick<VectorSearchStatus, "method" | "state" | "reason">): Phase {
  if (status.state === "failed") return "failed";
  if (status.state === "off" && status.method === "hnsw") return "off";
  if (status.state === "building")
    return status.reason === "queued" || status.reason === "held" ? status.reason : "building";
  return status.reason === "warming" ? "warming" : "ready";
}

/** The server's sentence beside a scope's phase, as the command line prints it: none
 *  without a reason, and none for a failed build answered `building`, the reason the server
 *  gives a build whose graphs failed to build, whose sentence says the index is being
 *  built. */
export function phaseDetail(status: Pick<VectorSearchStatus, "method" | "state" | "reason" | "detail">): string {
  const reason = status.reason ?? "";
  if (!reason || (phaseOf(status) === "failed" && reason === "building")) return "";
  return status.detail ?? "";
}

/** Whether the phase moves on by itself, so the status is read again. */
export const moving = (phase: Phase): boolean => phase !== "ready" && phase !== "failed" && phase !== "off";

/** A scope's name: its label where it has one (a repository's `repository@branch`), else
 *  the words for its id. A viewer reads another agent's scope as `agent#<n>`. */
export function scopeLabel(s: { scope: string; label?: string }): string {
  if (s.label) return s.label;
  const { scope } = s;
  if (scope === "") return "Whole namespace";
  if (scope === "private") return "Private memories";
  if (scope === "shared") return "Shared memories";
  if (scope === "chunks") return "Memory chunks";
  if (scope === "derived") return "Derived shadow";
  if (scope === "mirror") return "Mirrored sources";
  if (scope.startsWith("agent:")) return `Agent ${scope.slice("agent:".length)}`;
  if (scope.startsWith("agent#")) return `An agent's conversations (${scope.slice("agent#".length)})`;
  return scope;
}

/** Whether the Vector search control sets a reported scope's method: the documents of a
 *  whole namespace, which is no repository's (a repository's settings set no method). */
export const setInControl = (e: { vector_class: VectorClass; scope: string; label: string }): boolean =>
  e.vector_class === "documents" && e.scope === "" && !e.label;

/** Where a namespace's Vector search settings open, as `PageLink` takes it: a collection's
 *  in the Library over the page's namespace `home`, any other namespace's on Namespaces in
 *  your org with that namespace as the page's. The link names no scope: the control shows
 *  the one it sets (`setInControl`). */
export function vectorSettingsLink(
  namespace: string,
  home: string,
): { view: View; query: Record<string, string>; namespace: string } {
  return isCollectionName(namespace)
    ? { view: "knowledge", query: { collection: namespace, settings_tab: "vector_search" }, namespace: home }
    : { view: "browse", query: { settings: "open", settings_tab: "vector_search" }, namespace };
}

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
 *  and still to serve is in phase `pendingBuild`, and whose graph that would help is
 *  refused for `graphRefused`. */
export function noRecommendationText(
  scope: string,
  pendingBuild?: VectorPendingBuild | null,
  graphRefused?: VectorGraphRefusal | null,
): string {
  if (scope === "mirror") return NO_RECOMMENDATION.mirror;
  return NO_RECOMMENDATION[pendingBuild ?? graphRefused ?? "other"];
}

/** The threshold fields Health words a scope by. */
type Evaluated = Pick<
  VectorSearchStatus,
  | "threshold_state"
  | "evaluated_method"
  | "pending_build"
  | "graph_refused"
  | "share"
  | "binding"
  | "filtered_share"
  | "recommended"
  | "projected_p95_ms"
  | "cpu_ms_per_search"
  | "flags"
>;

/** Health's sentence on a scope past its method's threshold, or whose graph is not helping
 *  its searches; null for any other. A scope that is both gets the threshold sentence alone,
 *  which says the graph is not helping too and recommends the threshold's methods. */
export function methodAlert(s: Evaluated, vectorClass: VectorClass, scope: string): string | null {
  const notHelping = (s.flags ?? []).includes("method_not_helping");
  const past = s.threshold_state === "report" || s.threshold_state === "over";
  if (!past && !notHelping) return null;
  const method = s.evaluated_method ? METHOD_SHORT[s.evaluated_method] : "scan";
  const bound =
    s.binding && typeof s.share === "number" ? bindingText(s.binding, s.share, method, s.filtered_share ?? null) : null;
  const recommended = s.recommended ?? [];
  const advice = recommended.length
    ? `Recommended: ${recommended.map((m) => METHOD_LABEL[m]).join(", ")}.`
    : noRecommendationText(scope, s.pending_build, s.graph_refused);
  const head = `${CLASS_LABEL[vectorClass]} · ${scopeLabel({ scope })}: `;
  if (!past) {
    const why = bound && (s.binding === "filtered_share" || s.binding === "below_minimum") ? `: ${bound}` : "";
    return `${head}the graph is not helping its searches${why}. ${advice}`;
  }
  const said = [`${head}${bound ?? "past its method's threshold"}.`];
  if (notHelping) said.push("The graph is also not helping its searches.");
  if (typeof s.projected_p95_ms === "number" && typeof s.cpu_ms_per_search === "number")
    said.push(
      `Projected p95 ${Math.round(s.projected_p95_ms)} ms, ${Math.round(s.cpu_ms_per_search)} ms CPU per search.`,
    );
  said.push(advice);
  return said.join(" ");
}
