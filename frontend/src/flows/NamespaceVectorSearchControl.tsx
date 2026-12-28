import { Fragment, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import {
  vectorSearchSet,
  vectorSearchStatus,
  type VectorClassStatus,
  type VectorDryRun,
  type VectorFallbackCost,
  type VectorGraphFallback,
  type VectorScopeStatus,
  type VectorSearchMethod,
  type VectorSearchSetAnswer,
  type VectorSearchStatus,
} from "../api";
import { toast, toastError } from "../components/Toast";
import { ListTime } from "../components/ui/ListTime";
import { parseChTime } from "../lib/chTime";
import { fmtInt } from "../lib/format";
import { useAbortableEffect, useVisiblePoll } from "../lib/hooks";
import { BUILT, LAST_VERIFIED, deadRowsPart, modelPart, partsPart } from "../lib/indexStateWords";
import { oneOf } from "../lib/oneOf";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore, viewHref } from "../lib/state";
import { useOpReason } from "../lib/useOpReason";

// The four methods, in the order the docs list them, and their names on the dashboard.
const METHODS = ["exact", "codes_first", "hnsw", "ivf"] as const;
export const METHOD_LABEL: Record<VectorSearchMethod, string> = {
  exact: "Exact scan",
  codes_first: "Compressed scan",
  hnsw: "Graph index (HNSW)",
  ivf: "Clusters (IVF)",
};
// What each method does, in view before a pick.
const METHOD_TEXT: Record<VectorSearchMethod, string> = {
  exact: "Compares your query with every vector at full precision.",
  codes_first: "Scans compressed codes of every vector, then ranks the best candidates at full precision.",
  hnsw: "Takes candidates from a graph index loaded in ClickHouse memory and ranks them at full precision. Searches with a filter keep scanning.",
  ivf: "Reads the clusters nearest the query from a compressed copy and ranks the candidates at full precision.",
};
// What a graph namespace reads while its graph cannot serve, and the names the choice, the
// cost line and the command line give each.
const FALLBACKS = ["copy", "exact"] as const;
export const FALLBACK_LABEL: Record<VectorGraphFallback, string> = {
  copy: "Coded copy",
  exact: "Exact scan",
};
const FALLBACK_TEXT: Record<VectorGraphFallback, string> = {
  copy: "Reads the compressed copy, through its nearest clusters once they are checked.",
  exact: "Compares your query with every vector at full precision.",
};
// A scope's phase as the command line prints it.
const PHASE_TEXT: Record<string, string> = {
  ready: "Ready",
  queued: "Queued",
  building: "Building",
  verifying: "Verifying",
  held: "Held",
  failed: "Failed",
  backfilling: "Backfilling",
  clustering: "Clustering",
  warming: "Warming",
  below_minimum: "Below minimum",
};
// The phases the status is read again in, every ten seconds.
const MOVING = new Set(["queued", "building", "verifying", "backfilling", "clustering", "warming"]);
const POLL_MS = 10_000;
// How the server counted a scope's memory, after the figure.
const COUNTED_BY: Record<string, string> = {
  observed: " loaded (observed)",
  block_capacity: " loaded (block model)",
};

/** A byte count as the server and the command line print it: `1.3 GiB`. */
function size(bytes: number): string {
  let value = bytes;
  for (const unit of ["B", "KiB", "MiB", "GiB"]) {
    if (value < 1024) return unit === "B" ? `${value} B` : `${value.toFixed(1)} ${unit}`;
    value /= 1024;
  }
  return `${value.toFixed(1)} TiB`;
}

/** A duration in one unit, rounded, as the command line prints it: `45 s`, `12 min`,
 *  `4 h`, `7 days`. */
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

const percent = (share: number) => `${Math.round(share * 100)}%`;

/** A scope's state in words: its phase with its progress, the server's sentence, and for
 *  a graph that serves, its checked recall and its sizes. A scope that follows a default
 *  no build reads waits for no build: the server's sentence says so without the phase. */
function stateText(scope: VectorScopeStatus): string {
  const progress = typeof scope.progress === "number" ? ` ${scope.progress}%` : "";
  const words = scope.reason === "default_not_built" ? [] : [`${PHASE_TEXT[scope.phase] ?? scope.phase}${progress}.`];
  if (scope.detail) words.push(scope.detail);
  if (scope.phase === "ready" && scope.serving === scope.configured && typeof scope.recall === "number") {
    words.push(
      `Checked on 30 of this namespace's own chunks: ${Math.round(scope.recall * 300)} of 300 true results found.`,
    );
  }
  if (scope.phase === "ready" && scope.serving === "hnsw" && typeof scope.memory_bytes === "number") {
    const counted = COUNTED_BY[scope.memory_counted_by ?? ""] ?? "";
    words.push(
      `The index takes ${size(scope.storage_bytes ?? 0)} on disk and ${size(scope.memory_bytes)} of ClickHouse memory${counted}.`,
    );
  }
  return words.join(" ");
}

/** The clusters of a scope with an `ivf` block, in the words the command line prints them:
 *  the serving generation and its clusters, or the copy read as one cluster, then the
 *  probes, the codes multiplier, the last check's recall, the fresh tier and whether
 *  upkeep is due, each part the answer holds. "" for any other scope. */
function ivfText(scope: VectorScopeStatus): string {
  const ivf = scope.ivf;
  if (!ivf) return "";
  let parts: string[] = [];
  if (scope.generation === 0) {
    parts = ["read as one cluster"];
  } else {
    if (scope.generation) parts.push(`generation ${fmtInt(scope.generation)}`);
    if (scope.clusters) parts.push(`${fmtInt(scope.clusters)} clusters`);
    if (ivf.clusters_capped_by && parts.length) parts[parts.length - 1] += ` (capped by ${ivf.clusters_capped_by})`;
  }
  parts.push(`probes ${fmtInt(ivf.probes)}`, `multiplier ${fmtInt(ivf.codes_multiplier)}`);
  if (typeof scope.recall === "number") {
    const strict =
      typeof ivf.checked_recall_strict === "number" ? ` (strict ${ivf.checked_recall_strict.toFixed(3)})` : "";
    parts.push(`recall ${scope.recall.toFixed(3)}${strict}`);
  }
  if (typeof scope.fresh_rows === "number") parts.push(`fresh tier ${fmtInt(scope.fresh_rows)} rows`);
  if (scope.recentre_due) parts.push("upkeep due");
  return `ivf: ${parts.join(", ")}`;
}

/** A ready graph on one line under its state: the embedding model with the vector width,
 *  when it was built and last verified, its parts and the share of its rows that are dead.
 *  A number is drawn as answered, zero included, and a part whose field the answer lacks
 *  is left out. Any other scope, and an answer with none of the fields, draw nothing. */
function IndexLine({ docs, scope }: { docs: VectorClassStatus; scope: VectorScopeStatus }) {
  if (scope.phase !== "ready" || scope.configured !== "hnsw") return null;
  const parts: { text: string; time?: string | null }[] = [];
  if (docs.embedding_model && docs.embedding_dim > 0) {
    parts.push({ text: modelPart(docs.embedding_model, docs.embedding_dim) });
  }
  // `ListTime` draws nothing for a time it cannot read, so its lead-in takes the same test.
  if (parseChTime(scope.built_at)) parts.push({ text: BUILT, time: scope.built_at });
  if (parseChTime(scope.verified_at)) parts.push({ text: LAST_VERIFIED, time: scope.verified_at });
  if (typeof scope.parts === "number") parts.push({ text: partsPart(scope.parts) });
  if (typeof scope.dead_share === "number") parts.push({ text: deadRowsPart(scope.dead_share) });
  if (parts.length === 0) return null;
  return (
    <p className="m-0 break-words text-xs text-text-muted" data-testid="vector-search-index">
      {parts.map(({ text, time }, i) => (
        <Fragment key={text}>
          {i > 0 && " · "}
          {text}
          {time && (
            <>
              {" "}
              <ListTime time={time} />
            </>
          )}
        </Fragment>
      ))}
    </p>
  );
}

/** Each ClickHouse replica of a graph searches can read, and whether it has loaded the
 *  graph: searches use it only once every replica has. A scope with no replicas draws
 *  nothing. */
function ReplicaLines({ scope }: { scope: VectorScopeStatus }) {
  const replicas = scope.replicas ?? [];
  if (replicas.length === 0) return null;
  return (
    <ul className="m-0 list-none space-y-0.5 p-0 text-xs text-text-muted" data-testid="vector-search-replicas">
      {replicas.map((r) => (
        <li key={r.replica} className="break-words">
          Replica {r.replica}:{" "}
          {r.warm ? (
            <>
              loaded
              {parseChTime(r.warmed_at) && (
                <>
                  {" "}
                  <ListTime time={r.warmed_at} />
                </>
              )}
              {typeof r.warmup_seconds === "number" && `, ${fmtInt(Math.round(r.warmup_seconds))} s after a restart`}
            </>
          ) : (
            "not loaded yet, searches read the fallback"
          )}
        </li>
      ))}
    </ul>
  );
}

/** The coded copy's line, with the status's own progress figure, as the command line
 *  prints it: `Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows) since …`, or
 *  `Vector copy: ready`. Nothing for a class with no copy. */
function CopyLine({ docs }: { docs: VectorClassStatus }) {
  const copy = docs.vector_copy;
  if (!copy) return null;
  if (copy.state !== "backfilling") {
    return (
      <p className="m-0 text-xs text-text-muted" data-testid="vector-search-copy">
        Vector copy: {copy.state}
      </p>
    );
  }
  const again = copy.reason === "copy_rows_missing" ? " (copy rows were missing)" : "";
  return (
    <p className="m-0 text-xs text-text-muted" data-testid="vector-search-copy">
      Vector copy: backfilling {copy.progress}% ({fmtInt(copy.copied)} of {fmtInt(copy.total)} rows)
      {parseChTime(copy.started_at) && (
        <>
          {" since "}
          <ListTime time={copy.started_at} />
        </>
      )}
      {again}
    </p>
  );
}

const _smallFigure = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 3, useGrouping: false });
/** A cost figure as the command line prints it: a whole number with separators from 1,000
 *  up, else three significant digits, never in exponent form. The branch is taken on the
 *  rounded figure, so 999.6 prints as 1,000. */
export const figure = (n: number) => (Number(n.toPrecision(3)) >= 1000 ? fmtInt(n) : _smallFigure.format(n));

/** What the searches a graph cannot serve cost through `fallback`, as the command line
 *  prints it, or with no `cost`, the searches of the last day not read, that it could not
 *  be read. */
export function fallbackCostLine(fallback: VectorGraphFallback, cost: VectorFallbackCost | null): string {
  const head = `When the graph cannot serve, the ${FALLBACK_LABEL[fallback].toLowerCase()}:`;
  if (!cost) return `${head} its cost could not be read.`;
  return (
    `${head} ${percent(cost.share)} of ${figure(cost.searches_per_second)} searches a second, ` +
    `${figure(cost.cpu_seconds_per_search)} CPU seconds each, ` +
    `${figure(cost.cpu_seconds_per_second)} CPU seconds a second (${cost.source}).`
  );
}

/** What a change would cost, one figure a line, as the command line prints it, the
 *  `fallback` the change names among them, then each warning with the setting that bounds
 *  it. */
export function dryRunLines(dry: VectorDryRun, fallback: VectorGraphFallback | null = null): string[] {
  const lines: string[] = [];
  if (dry.parts) {
    lines.push(
      `Partitions: ${fmtInt(dry.partitions)}; parts: ${fmtInt(dry.parts)}; the index table will hold ${fmtInt(dry.table_parts)} of ${fmtInt(dry.part_budget)}`,
    );
  }
  lines.push(`Loaded memory: ${size(dry.memory_bytes)}; storage: ${size(dry.storage_bytes)}`);
  lines.push(
    `Build: ${durationText(dry.build_seconds)}; rebuild: ${durationText(dry.rebuild_seconds)}; cold load: ${durationText(dry.cold_load_seconds)}`,
  );
  if (typeof dry.dead_row_rebuild_seconds === "number") {
    lines.push(`Rebuilt for dead rows about every ${durationText(dry.dead_row_rebuild_seconds)}`);
  }
  if (typeof dry.p95_ms === "number") {
    const cpu =
      typeof dry.cpu_ms_per_search === "number"
        ? `; CPU per search: ${fmtInt(Math.round(dry.cpu_ms_per_search))} ms`
        : "";
    lines.push(`Search p95: ${fmtInt(Math.round(dry.p95_ms))} ms${cpu}`);
  }
  if (typeof dry.org_share === "number") lines.push(`Organization share of loaded memory: ${percent(dry.org_share)}`);
  if (typeof dry.deployment_share === "number") {
    lines.push(`Deployment share of loaded memory: ${percent(dry.deployment_share)}`);
  }
  if (typeof dry.clusters === "number") lines.push(`Clusters: ${fmtInt(dry.clusters)}`);
  if (fallback) lines.push(fallbackCostLine(fallback, dry.fallback_cost ?? null));
  for (const w of dry.warnings) lines.push(`Warning: ${w.text}${w.setting ? ` (${w.setting})` : ""}`);
  return lines;
}

/** Each class's default, read-only; a platform admin is pointed at Deployment settings,
 *  where the defaults are changed. */
function ClassDefaults({ status }: { status: VectorSearchStatus }) {
  const navigate = useStore((s) => s.navigate);
  return (
    <div className="space-y-1 text-xs text-text-muted" data-testid="vector-search-defaults">
      <p className="m-0">
        Class defaults:{" "}
        {status.classes.map((c) => `${c.vector_class} ${METHOD_LABEL[c.default] ?? c.default}`).join(", ")}.
      </p>
      {status.can_change_defaults && (
        <p className="m-0">
          A platform admin changes them in{" "}
          <a
            href={viewHref("admin:settings")}
            onClick={(e) => {
              if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
              e.preventDefault();
              navigate("admin:settings");
            }}
          >
            Deployment settings
          </a>
          .
        </p>
      )}
    </div>
  );
}

/** What the status read answered: null while it is out, "absent" from a server that does
 *  not serve the operation, "failed" when it gave no answer. */
type Read = VectorSearchStatus | "absent" | "failed" | null;

/** The dry run on screen: the method or the fallback it weighed and the server's answer. */
type Dry = {
  method: VectorSearchMethod | null;
  fallback: VectorGraphFallback | null;
  answer: VectorSearchSetAnswer;
};

/** A namespace's document vector search method, in the settings dialog: the method of the
 *  whole namespace's documents, what it reads while its graph cannot serve (offered once
 *  the method is the graph index, the one it applies to), its state (with its clusters,
 *  for a scope read through them, and one line a ClickHouse replica of a graph searches
 *  can read), the coded copy's progress and each class's default. A pick of either sends
 *  a dry run and shows what the change would cost, the fallback's share of the searches
 *  and CPU among it; only Confirm sends the change, which names the one picked alone, and
 *  Cancel sends nothing. A namespace with no documents, a server that does not serve the
 *  operations and a caller who may not read the status show `empty`. */
export function NamespaceVectorSearchControl({
  org,
  namespace,
  empty,
}: {
  org: string;
  namespace: string;
  empty: ReactNode;
}) {
  const reads = useOpReason("knowledge.vector_search_status", namespace) === null;
  // Why the caller cannot set the method, or null: the control stays in view either way.
  const setReason = useOpReason("knowledge.vector_search_set", namespace);
  const [read, setRead] = useState<Read>(null);
  const [dry, setDry] = useState<Dry | null>(null);
  const [busy, setBusy] = useState(false);
  // The newest call's number: an answer to an earlier one never replaces a later one's.
  const calls = useRef(0);
  const reasonId = useId();
  const tradeId = useId();
  const fallbackId = useId();

  useAbortableEffect(
    (signal, live) => {
      if (!reads) return;
      const call = ++calls.current;
      vectorSearchStatus({ org, namespace }, { signal })
        .then((r) => live() && call === calls.current && setRead(r))
        .catch((e) => live() && call === calls.current && setRead(isOpAbsent(e) ? "absent" : "failed"));
    },
    [org, namespace, reads],
  );

  const status = read === "failed" || read === "absent" ? null : read;
  const docs = status?.classes.find((c) => c.vector_class === "documents");
  const scope = docs?.scopes.find((s) => s.scope === "");
  // The method the namespace set, or null where it follows the class default, which no
  // build reads: a pick of the default's own method is a change then, and the scope
  // moves on only once one is set.
  const stored = scope?.source === "override" ? scope.configured : null;
  useVisiblePoll(
    () => {
      const call = ++calls.current;
      // A read that fails keeps what the last one answered.
      vectorSearchStatus({ org, namespace })
        .then((r) => call === calls.current && setRead(r))
        .catch(() => undefined);
    },
    POLL_MS,
    // Not while a call is out or a dry run waits: their answers are the newer state.
    ((stored !== null && MOVING.has(scope?.phase ?? "")) || docs?.vector_copy?.state === "backfilling") &&
      !busy &&
      !dry,
  );

  if (read === "failed") {
    return <p className="m-0 text-xs text-text-muted">The document vector search method could not be read.</p>;
  }
  // Nothing while the read is out; nothing to choose where it cannot be read, from a
  // server without it, or for a namespace that holds no document vectors.
  if (reads && read === null) return null;
  if (!status || !docs || !scope) return empty;

  const canSet = setReason === null;
  const refused = scope.refused ?? {};
  // Why the control, or one of its entries, cannot be used: the role first, then the
  // refusals of the methods the namespace has not set.
  const reason =
    setReason ??
    METHODS.filter((m) => m !== stored && refused[m])
      .map((m) => `${METHOD_LABEL[m]}: ${refused[m]}`)
      .join(" ");

  /** Weigh `method` or `fallback`: a dry run, whose answer stays on screen until Confirm
   *  or Cancel. */
  const weigh = async (method: VectorSearchMethod | null, fallback: VectorGraphFallback | null = null) => {
    const call = ++calls.current;
    setBusy(true);
    try {
      const answer = await vectorSearchSet({ org, namespace }, method, { dryRun: true, fallback });
      if (call === calls.current) setDry({ method, fallback, answer });
    } catch (e) {
      toastError("The change could not be weighed", e);
    } finally {
      setBusy(false);
    }
  };

  /** Send the change the dry run weighed; the answer is the status after it. */
  const apply = async ({ method, fallback }: Dry) => {
    const call = ++calls.current;
    setBusy(true);
    try {
      const after = await vectorSearchSet({ org, namespace }, method, { fallback });
      if (call === calls.current) setRead(after);
      setDry(null);
      const what = method === null ? "Fallback set" : "Vector search method set";
      toast(after.changed ? what : "Nothing changed", "ok");
    } catch (e) {
      toastError("The vector search method was not set", e);
    } finally {
      setBusy(false);
    }
  };

  // A server a release behind ignores a field it does not know: nothing is applied then.
  const ignored = dry?.answer.ignored_args ?? [];
  const retry = !dry && stored !== null && scope.phase === "failed";

  return (
    <fieldset className="min-w-0 space-y-2">
      <legend className="mb-1 text-sm text-text">Document vector search</legend>
      <Select
        label="Vector search method"
        value={dry?.method ?? scope.configured}
        disabled={!canSet || busy}
        triggerProps={{ "aria-describedby": reason ? `${reasonId} ${tradeId}` : tradeId }}
        onSelect={(v) => {
          const next = oneOf(METHODS, v);
          if (!next) return;
          if (next === stored) setDry(null);
          else void weigh(next);
        }}
        // A refused method stays listed; the one the namespace set is never disabled.
        options={METHODS.map((m) => ({
          value: m,
          label: METHOD_LABEL[m],
          disabled: m !== stored && Boolean(refused[m]),
        }))}
      />
      {reason && (
        <p id={reasonId} className="m-0 text-xs text-text-muted">
          {reason}
        </p>
      )}
      <div id={tradeId} className="space-y-1 text-xs leading-relaxed text-text-muted" data-testid="vector-search-trade">
        {METHODS.map((m) => (
          <p key={m} className="m-0">
            <span className="font-medium text-text">{METHOD_LABEL[m]}</span>
            {m === docs.default ? ", the default" : ""}. {METHOD_TEXT[m]}
          </p>
        ))}
      </div>
      {/* The fallback answers while a graph cannot serve, so only a namespace set to the
          graph index reads it; an older server answers no fallback, and takes none. */}
      {scope.fallback && scope.configured === "hnsw" && (
        <>
          <Select
            label="When the graph cannot serve"
            value={dry?.fallback ?? scope.fallback}
            disabled={!canSet || busy}
            triggerProps={{ "aria-describedby": fallbackId }}
            onSelect={(v) => {
              const next = oneOf(FALLBACKS, v);
              if (!next) return;
              if (next === scope.fallback) setDry(null);
              else void weigh(null, next);
            }}
            options={FALLBACKS.map((f) => ({ value: f, label: FALLBACK_LABEL[f] }))}
          />
          <div id={fallbackId} className="space-y-1 text-xs leading-relaxed text-text-muted">
            {FALLBACKS.map((f) => (
              <p key={f} className="m-0">
                <span className="font-medium text-text">{FALLBACK_LABEL[f]}</span>. {FALLBACK_TEXT[f]}
              </p>
            ))}
          </div>
        </>
      )}
      {/* In the page from the start, so a screen reader announces each change of state. */}
      <p role="status" className="m-0 text-sm">
        {stateText(scope)}
      </p>
      <IndexLine docs={docs} scope={scope} />
      <ReplicaLines scope={scope} />
      {scope.ivf && (
        <p className="m-0 break-words text-xs text-text-muted" data-testid="vector-search-ivf">
          {ivfText(scope)}
        </p>
      )}
      {(scope.warnings ?? []).map((w) => (
        <p key={w.code} className="m-0 text-xs text-text-muted" data-testid="vector-search-warning">
          {w.text}
        </p>
      ))}
      <CopyLine docs={docs} />
      <ClassDefaults status={status} />
      {canSet && dry && (
        <div className="space-y-1 rounded border border-border p-2" data-testid="vector-search-dry-run">
          <p className="m-0 text-sm">
            {dry.method === null
              ? `Dry run: nothing changed. When the graph cannot serve, the whole namespace would read the ${FALLBACK_LABEL[dry.fallback ?? "copy"].toLowerCase()}:`
              : `Dry run: nothing changed. ${METHOD_LABEL[dry.method]} for the whole namespace would take:`}
          </p>
          {dry.answer.dry_run && (
            <ul className="m-0 list-none space-y-0.5 p-0 text-xs">
              {/* A change of the fallback alone builds nothing: its cost line alone. */}
              {(dry.method === null && dry.fallback
                ? [fallbackCostLine(dry.fallback, dry.answer.dry_run.fallback_cost ?? null)]
                : dryRunLines(dry.answer.dry_run, dry.fallback)
              ).map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          )}
          {ignored.length > 0 && (
            <p className="m-0 text-xs">
              The server does not take {ignored.join(", ")} yet; nothing can be changed here.
            </p>
          )}
          <div className="flex gap-2">
            <Button
              type="primary"
              htmlType="button"
              onClick={() => void apply(dry)}
              disabled={busy || ignored.length > 0}
            >
              Confirm
            </Button>
            <Button type="secondary" htmlType="button" onClick={() => setDry(null)} disabled={busy}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      {canSet && retry && (
        <Button type="primary" htmlType="button" onClick={() => void weigh(scope.configured)} disabled={busy}>
          Retry build
        </Button>
      )}
    </fieldset>
  );
}
