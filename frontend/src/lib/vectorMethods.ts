// How a vector threshold report, a scope's method and state, and the size of a vector
// index are worded. server/knowledge/domain/vector_search_option.py holds the same two
// report maps and the method words; all three are tested against
// vectorBindingText.fixture.json, so a template changes in every place. The phase words and
// the copy, progress and serving lines are the command line's too
// (server/cli/knowledge_vector_search.py), tested against vectorStatusProgress.fixture.json.

import type {
  VectorBinding,
  VectorClass,
  VectorCopyStatus,
  VectorFallbackCost,
  VectorGraphFallback,
  VectorGraphRefusal,
  VectorPendingBuild,
  VectorScopeStatus,
  VectorScopeThreshold,
  VectorSearchMethod,
  VectorSearchStatus,
} from "../api";
import { fmtInt } from "./format";
import { isCollectionName } from "./namespace";
import type { View } from "./state";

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

/** What a report with no recommended method says in its place: a scope's no set writes (a
 *  mirror, memory chunks), else the phase of the scope's configured method that serves nothing
 *  yet, else why a graph or clusters that would help are refused now, else the last. */
export const NO_RECOMMENDATION = {
  mirror: "No method to change: mirrored sources keep compressed scan in this release.",
  chunks:
    "No method to change: the chunks scope follows the namespace's private and shared memory scopes; set those scopes to change it.",
  queued:
    "No method to change: the graph or cluster index configured for this scope waits to be built, and searches scan until it is ready.",
  building:
    "No method to change: the graph or cluster index configured for this scope is building, and searches scan until it is ready.",
  held: "No method to change: the build of the graph configured for this scope is held, and searches scan until it is ready.",
  moving:
    "No method to change: the method set for this scope serves once its recall check passes, and the method it moves from serves until then.",
  indexes_off:
    "No method to change: a graph or cluster index would bring this scope below its threshold, but vector indexes are turned off for this deployment while vector_index_memory_budget_bytes is 0.",
  fleet_upgrading:
    "No method to change now: a graph or cluster index would bring this scope below its threshold, but both are refused until every server runs this release.",
  clickhouse_release:
    "No method to change now: a graph would bring this scope below its threshold, but graphs are refused while a ClickHouse replica is below Loom's floor or its version cannot be read.",
  part_budget:
    "No method to change now: a graph would bring this scope below its threshold, but every index table it could take is at its part budget or the organization's share of it, or their parts cannot be read.",
  memory_budget:
    "No method to change now: a graph or cluster index would bring this scope below its threshold, but it would pass the vector index memory budget or the organization's share of it.",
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

/** A duration in one unit, halves rounded up, as the server and the command line print it:
 *  `45 s`, `12 min`, `4 h`, `7 days`. */
export function durationText(seconds: number): string {
  const whole = Math.max(0, Math.round(seconds));
  if (whole < 60) return `${whole} s`;
  const minutes = Math.round(whole / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.round(whole / 3600);
  if (hours < 24) return `${hours} h`;
  const days = Math.round(whole / 86400);
  return days === 1 ? "1 day" : `${days} days`;
}

/** What `share` is a share of, in `BINDING_TEXT`'s words. */
export function bindingText(binding: VectorBinding, share: number, method: string, filtered: number | null): string {
  return BINDING_TEXT[binding]
    .replace("{share}", String(percent(share)))
    .replace("{method}", method)
    .replace("{filtered}", String(percent(filtered ?? 0)));
}

/** The sentence a report of `scope` with no recommended method shows, whose configured
 *  method still to serve is in phase `pendingBuild`, and whose graph or clusters that would
 *  help are refused for `graphRefused`. A scope no set writes, a mirror or memory chunks,
 *  says why. */
export function noRecommendationText(
  scope: string,
  pendingBuild?: VectorPendingBuild | null,
  graphRefused?: VectorGraphRefusal | null,
): string {
  if (scope === "mirror" || scope === "chunks") return NO_RECOMMENDATION[scope];
  return NO_RECOMMENDATION[pendingBuild ?? graphRefused ?? "other"];
}

/** The four methods, cheapest first, as the docs list them. */
export const METHODS: readonly VectorSearchMethod[] = ["exact", "codes_first", "hnsw", "ivf"];

/** Each method's name. */
export const METHOD_LABEL: Record<VectorSearchMethod, string> = {
  exact: "Exact scan",
  codes_first: "Compressed scan",
  hnsw: "Graph index (HNSW)",
  ivf: "Clusters (IVF)",
};

/** The name a sentence gives a method, so "Serving" never repeats what the label says: the
 *  server's words for a method in every sentence it sends. */
export const METHOD_SHORT: Record<VectorSearchMethod, string> = {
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

/** What a documents scope reads while its graph cannot serve, as the dialog offers them. */
export const FALLBACKS: readonly VectorGraphFallback[] = ["copy", "exact"];

/** Each fallback's name; the cost line, like the command line, gives it in lower case. */
export const FALLBACK_LABEL: Record<VectorGraphFallback, string> = {
  copy: "Coded copy",
  exact: "Exact scan",
};

const _smallFigure = new Intl.NumberFormat(undefined, {
  maximumSignificantDigits: 3,
  useGrouping: false,
});
/** A cost figure as the command line prints it: a whole number with separators from 1,000
 *  up, else three significant digits, never in exponent form. The branch is taken on the
 *  rounded figure, so 999.6 prints as 1,000. */
export const figure = (n: number): string => (Number(n.toPrecision(3)) >= 1000 ? fmtInt(n) : _smallFigure.format(n));

/** What the searches a graph cannot serve cost through `fallback`, as the command line
 *  prints it, or with no `cost`, the searches of the last day not read, that it could not
 *  be read. */
export function fallbackCostLine(fallback: VectorGraphFallback, cost: VectorFallbackCost | null): string {
  const head = `When the graph cannot serve, the ${FALLBACK_LABEL[fallback].toLowerCase()}:`;
  if (!cost) return `${head} its cost could not be read.`;
  return (
    `${head} ${percent(cost.share)}% of ${figure(cost.searches_per_second)} searches a second, ` +
    `${figure(cost.cpu_seconds_per_search)} CPU seconds each, ` +
    `${figure(cost.cpu_seconds_per_second)} CPU seconds a second (${cost.source}).`
  );
}

// A method or class a later server adds reads as it is sent, in every place that names it.
/** A method's name. */
export const methodLabel = (method: string): string => METHOD_LABEL[method as VectorSearchMethod] ?? method;
/** A method's name in a sentence. */
export const methodWord = (method: string): string => METHOD_SHORT[method as VectorSearchMethod] ?? method;
/** A vector class's name. */
export const classLabel = (vectorClass: string): string => CLASS_LABEL[vectorClass as VectorClass] ?? vectorClass;

/** Where a scope's index stands, as the status answers it. */
export type VectorPhase =
  | "ready"
  | "queued"
  | "building"
  | "verifying"
  | "held"
  | "failed"
  | "backfilling"
  | "clustering"
  | "warming"
  | "below_minimum";

/** One word per phase; the command line prints the same ones. */
export const PHASE_TEXT: Record<VectorPhase, string> = {
  ready: "Ready",
  queued: "Waiting for a build slot",
  building: "Building",
  verifying: "Verifying recall",
  held: "Held",
  failed: "Build failed",
  backfilling: "Backfilling",
  clustering: "Clustering",
  warming: "Loading on replicas",
  below_minimum: "Below the graph minimum",
};

/** A phase's word; a phase a later server adds reads as it is sent. */
export const phaseWord = (phase: string): string => PHASE_TEXT[phase as VectorPhase] ?? phase;

// The phases a scope leaves by itself, so the status is read again while one holds.
const TRANSIENT: ReadonlySet<string> = new Set([
  "queued",
  "building",
  "verifying",
  "backfilling",
  "clustering",
  "warming",
]);

/** Whether a scope follows a class default that no build reads, as the server's reason
 *  says (`default_not_built`): its phase may say `queued`, yet nothing begins until the
 *  method is set for it. A default whose build is coming (a graph the discovery queued, or
 *  one that waits for its back-fill or budget room) is not, nor is a default while every
 *  index is switched off (`disabled`), a reason that says only that (`noBuildComing`). The
 *  command line's `follows_unbuilt` (server/cli/knowledge_vector_search.py) is tested
 *  against the same scopes. */
export const followsUnbuilt = (s: Pick<VectorScopeStatus, "source" | "reason">): boolean =>
  s.source === "default" && s.reason === "default_not_built";

/** Whether no build moves the scope on: it follows a default no build reads, or every
 *  index is switched off (the reason `disabled`), which leaves a graph or clusters in the
 *  phase their rows hold, `queued`, `building` or `ready`. Its phase is left unsaid, as the
 *  command line's `no_build_coming` leaves it, tested against the same scopes. */
export const noBuildComing = (s: Pick<VectorScopeStatus, "source" | "reason">): boolean =>
  followsUnbuilt(s) || s.reason === "disabled";

/** Whether the scope's phase moves on by itself. */
export const transient = (s: Pick<VectorScopeStatus, "source" | "reason" | "phase">): boolean =>
  TRANSIENT.has(s.phase) && !noBuildComing(s);

/** The phase with the server's whole percent where it sends one, never rounded or
 *  defaulted here: "Clustering 42%", "Ready". */
export function progressText(s: Pick<VectorScopeStatus, "phase" | "progress">): string {
  const word = phaseWord(s.phase);
  return typeof s.progress === "number" ? `${word} ${s.progress}%` : word;
}

/** The method searches use now, with an `ivf` scope's clusters where the answer counts
 *  them: "Serving IVF, 812 clusters". A count of none (a viewer's, or a scope read as one
 *  cluster, whose sentence says why) is left out. */
export function servingText(s: Pick<VectorScopeStatus, "serving" | "clusters">): string {
  const clusters = s.serving === "ivf" && s.clusters ? `, ${fmtInt(s.clusters)} clusters` : "";
  return `Serving ${methodWord(s.serving)}${clusters}`;
}

/** A class's coded copy, with the status's own progress figure, as the command line prints
 *  it up to the back-fill's start: "Vector copy: backfilling 42% (1,234,567 of 2,939,445
 *  rows)", "Vector copy: ready". `copyNote` follows that start. */
export function copyText(c: VectorCopyStatus): string {
  if (c.state !== "backfilling") return `Vector copy: ${c.state}`;
  return `Vector copy: backfilling ${c.progress}% (${fmtInt(c.copied)} of ${fmtInt(c.total)} rows)`;
}

/** What ends a back-filling copy's line, after its start, when the server found copy rows
 *  missing: " (copy rows were missing)", as the command line prints it; else nothing. */
export const copyNote = (c: VectorCopyStatus): string =>
  c.state === "backfilling" && c.reason === "copy_rows_missing" ? " (copy rows were missing)" : "";

/** The org's use of the index budgets, an admin's line: "Organization budget use: memory
 *  42%, parts 18%", or the memory budget switched off. */
export function budgetText(b: NonNullable<VectorSearchStatus["org_budget"]>): string {
  const memory = b.memory_share === null ? "index memory budget switched off" : `memory ${percent(b.memory_share)}%`;
  const parts = b.parts_share === null ? "" : `, parts ${percent(b.parts_share)}%`;
  return `Organization budget use: ${memory}${parts}`;
}

/** A scope's name: its label where it has one (`repository@branch`), else words for its
 *  id. A viewer reads an agent's scope as `agent#<n>`. Takes a status scope or a report
 *  entry alike. */
export function scopeLabel(s: { scope: string; label?: string }): string {
  if (s.label) return s.label;
  const named: Record<string, string> = {
    "": "Whole namespace",
    private: "Namespace's own memories",
    shared: "Shared memories",
    chunks: "Memory chunks",
    derived: "Derived shadow",
    mirror: "Mirrored sources",
  };
  if (s.scope in named) return named[s.scope];
  if (s.scope.startsWith("agent:")) return `Agent ${s.scope.slice("agent:".length)}`;
  if (s.scope.startsWith("agent#")) return `An agent's conversations (${s.scope.slice("agent#".length)})`;
  return s.scope;
}

/** What a derived shadow's scope with no method of its own takes, as its row and the
 *  change dialog name it: the scan that ranks the shadow's rows, whatever the class
 *  default, which can be a graph no shadow takes (the server's `scope_default`). */
export const SHADOW_DEFAULT = "Default (the shadow's scan)";

/** The default a scope with no method of its own follows, as its row names it. */
export const defaultNote = (scope: string): string => (scope === "derived" ? SHADOW_DEFAULT : "Class default");

/** The scopes no set writes, as `class/scope`, the server's read-only list
 *  (vectorBindingText.fixture.json holds it for both sides' tests): the memory chunks
 *  follow the memory scopes, memory's derived shadow is ranked by the memory scan, and
 *  mirrored sources keep the method their access rule fixes. */
export const READ_ONLY: ReadonlySet<string> = new Set(["documents/mirror", "memory/chunks", "memory/derived"]);

/** Whether a scope's method is set from its row. */
export const settable = (vectorClass: VectorClass, scope: string): boolean => !READ_ONLY.has(`${vectorClass}/${scope}`);

/** Where a namespace's Vector search settings open, as `PageLink` takes it: a collection's
 *  in the Library over the page's namespace `home`, any other namespace's on Namespaces in
 *  your org with that namespace as the page's. The link names no scope: the settings list
 *  every class and scope of the namespace. */
export function vectorSettingsLink(
  namespace: string,
  home: string,
): { view: View; query: Record<string, string>; namespace: string } {
  return isCollectionName(namespace)
    ? { view: "knowledge", query: { collection: namespace, settings_tab: "vector_search" }, namespace: home }
    : { view: "browse", query: { settings: "open", settings_tab: "vector_search" }, namespace };
}

/** Health's sentence on a scope past its method's threshold, or whose graph is not helping
 *  its searches, from what the threshold watch found of it; null for any other. A scope
 *  that is both gets the threshold sentence alone, which says the graph is not helping too
 *  and recommends the threshold's methods. */
export function methodAlert(
  t: VectorScopeThreshold,
  vectorClass: VectorClass,
  s: { scope: string; label?: string },
): string | null {
  const notHelping = t.flags.includes("method_not_helping");
  const past = t.threshold_state === "report" || t.threshold_state === "over";
  if (!past && !notHelping) return null;
  const bound = t.binding
    ? bindingText(t.binding, t.share, methodWord(t.evaluated_method), t.filtered_share ?? null)
    : null;
  const advice = t.recommended.length
    ? `Recommended: ${t.recommended.map(methodLabel).join(", ")}.`
    : noRecommendationText(s.scope, t.pending_build, t.graph_refused);
  const head = `${classLabel(vectorClass)} · ${scopeLabel(s)}: `;
  if (!past) {
    const why = bound && (t.binding === "filtered_share" || t.binding === "below_minimum") ? `: ${bound}` : "";
    return `${head}the graph is not helping its searches${why}. ${advice}`;
  }
  return [
    `${head}${bound ?? "past its method's threshold"}.`,
    ...(notHelping ? ["The graph is also not helping its searches."] : []),
    `Projected p95 ${fmtInt(Math.round(t.projected_p95_ms))} ms, ${fmtInt(Math.round(t.cpu_ms_per_search))} ms CPU per search.`,
    advice,
  ].join(" ");
}
